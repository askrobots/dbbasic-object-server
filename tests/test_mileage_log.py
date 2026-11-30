"""A mileage log an auditor can follow, and the reimbursement it produces.

A trip in your own car on business is reimbursed per mile at the year's
rate; the log -- date, odometer, from, to, why -- is the receipt. So the
log must be as hard to fudge as a receipt: readings that go backwards,
two trips claiming the same miles, a rate somebody remembered instead of
the one on file, and approving your own trip are each refused. Rates are
the operator's rows (mileage_rates), never code; the numbers below are test
data, not statements of any year's IRS rate.

Through the real ASGI app with enforcement on and event handlers on, as
ann (drives her own car), mia (role:manager, approves) and fin
(role:finance, keeps the rates).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import object_change_dispatch
import object_handlers
import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
LOGS = "/collections/mileage_logs/records"
RATE_2025 = 7000          # test data: 70.00 cents a mile
RATE_2023 = 6550          # test data: 65.50 cents a mile, the half cent is the point


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    object_handlers.invalidate()
    with Sandbox(["app-nav", "app-settings", "app-intake", "app-finance"]) as sandbox:
        sandbox.add_user("ann")
        sandbox.add_user("bob")
        sandbox.add_user("mia", roles=["manager"])
        sandbox.add_user("fin", roles=["finance"])
        for year, rate in ((2025, RATE_2025), (2023, RATE_2023)):
            ok(sandbox.call("fin", "POST", "/collections/mileage_rates/records", {
                "year": year, "rate_hundredths_cent": rate, "owner_id": "fin",
                "source_url": "https://www.irs.gov/tax-professionals/standard-mileage-rates",
                "source_date": f"{year - 1}-12-19"}))
        yield sandbox
    object_handlers.invalidate()


def ok(answer, status=(200, 201)):
    code, body = answer
    assert code in (status if isinstance(status, tuple) else (status,)), body
    return body


def refused(answer, status):
    code, body = answer
    assert code == status, body
    return body.get("error") if isinstance(body, dict) else body


def vehicle(box, who="ann", ownership="personal", name=None):
    return ok(box.call(who, "POST", "/collections/vehicles/records", {
        "name": name or f"{who}'s car", "ownership": ownership, "owner_id": who}))["record"]["id"]


def trip(box, vehicle_id, who="ann", start=10_000, end=10_123, day="2025-04-02", **extra):
    body = {"vehicle_id": vehicle_id, "trip_date": day, "from_place": "Office",
            "to_place": "Acme, Round Rock", "business_purpose": "Quarterly review with Acme",
            "owner_id": who, **extra}
    if start is not None:
        body["start_odometer"] = start
    if end is not None:
        body["end_odometer"] = end
    return box.call(who, "POST", LOGS, body)


def approve(box, log_id, who="ann"):
    ok(box.call(who, "PUT", f"{LOGS}/{log_id}", {"status": "submitted"}))
    return box.call("mia", "PUT", f"{LOGS}/{log_id}", {"status": "approved"})


def expense_for(box, log_id):
    body = ok(box.call("admin", "GET", f"/collections/expenses/records?generated_from=mileage_logs/{log_id}"))
    return body["records"]


def test_the_miles_are_worked_out_from_the_odometer(box):
    record = ok(trip(box, vehicle(box)))["record"]
    assert record["miles"] == "123"


def test_an_end_reading_at_or_below_the_start_is_refused(box):
    car = vehicle(box)
    assert "greater than the start" in refused(trip(box, car, start=500, end=400), 400)
    assert "greater than the start" in refused(trip(box, car, start=500, end=500), 400)


def test_a_log_needs_a_purpose_and_places(box):
    car = vehicle(box)
    refused(box.call("ann", "POST", LOGS, {"vehicle_id": car, "trip_date": "2025-04-02",
                                           "miles": 10, "from_place": "A", "to_place": "B",
                                           "owner_id": "ann"}), 400)


def test_overlapping_odometer_ranges_in_one_vehicle_are_refused(box):
    car = vehicle(box)
    ok(trip(box, car, start=1000, end=1100))
    assert "overlaps" in refused(trip(box, car, start=1050, end=1200), 409)
    assert "overlaps" in refused(trip(box, car, start=900, end=1001), 409)
    assert "overlaps" in refused(trip(box, car, start=1010, end=1020), 409)
    ok(trip(box, car, start=1100, end=1150))            # starts where the last one ended
    ok(trip(box, vehicle(box, name="second car"), start=1000, end=1100))   # another vehicle


def test_a_rejected_trip_frees_its_miles_for_the_corrected_one(box):
    car = vehicle(box)
    first = ok(trip(box, car, start=1000, end=1100))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{first['id']}", {"status": "submitted"}))
    ok(box.call("mia", "PUT", f"{LOGS}/{first['id']}", {"status": "rejected"}))
    ok(trip(box, car, start=1000, end=1090))
    # ...and the rejected one cannot be reopened onto miles now taken.
    assert "overlaps" in refused(box.call("ann", "PUT", f"{LOGS}/{first['id']}", {"status": "draft"}), 409)


def test_a_writer_below_the_hook_meets_the_same_odometer_rules(box):
    car = vehicle(box)
    ok(trip(box, car, start=1000, end=1100))
    row = {"vehicle_id": car, "trip_date": "2025-04-03", "start_odometer": "1099",
           "end_odometer": "1200", "miles": "101", "from_place": "A", "to_place": "B",
           "business_purpose": "Import", "owner_id": "ann"}
    with pytest.raises(object_records.CheckRefusedError, match="overlaps"):
        object_records.create_collection_record("mileage_logs", row, base_dir=box.data_dir,
                                                roots=[box.objects_dir])
    with pytest.raises(object_records.CheckRefusedError, match="readings say 100"):
        object_records.create_collection_record(
            "mileage_logs", {**row, "start_odometer": "1100", "miles": "5"},
            base_dir=box.data_dir, roots=[box.objects_dir])


def test_nobody_logs_trips_in_somebody_elses_vehicle(box):
    annes = vehicle(box)
    assert refused(trip(box, annes, who="bob"), 400)


def test_approval_stamps_the_years_rate_and_creates_one_reimbursable_expense(box):
    log = ok(trip(box, vehicle(box), start=20_000, end=20_123))["record"]
    approved = ok(approve(box, log["id"]))["record"]
    # 123 miles x 70.00 cents = 8610 cents, exactly
    assert (approved["rate_year"], approved["rate_hundredths_cent"], approved["reimbursement_cents"]) == (
        "2025", str(RATE_2025), "8610")
    [expense] = expense_for(box, log["id"])
    assert (expense["amount_cents"], expense["paid_by"], expense["status"]) == ("8610", "personal", "approved")
    assert (expense["category_id"], expense["approved_by"], expense["owner_id"]) == ("expcat_mileage", "mia", "ann")
    assert expense["business_purpose"] == "Quarterly review with Acme"
    assert (expense["deductible_cents"], expense["receipt_required"]) == ("8610", "false")
    # replaying the event creates nothing more
    object_handlers.invalidate()
    for _ in range(2):
        object_records.update_collection_record("mileage_logs", log["id"], {"notes": "seen"},
                                                base_dir=box.data_dir, roots=[box.objects_dir])
        box.call("mia", "PUT", f"{LOGS}/{log['id']}", {"notes": "seen again"})
    assert len(expense_for(box, log["id"])) == 1


def test_a_half_cent_rate_rounds_half_up_once(box):
    log = ok(trip(box, vehicle(box), start=0, end=123, day="2023-06-01"))["record"]
    approved = ok(approve(box, log["id"]))["record"]
    # 123 x 65.50 = 8056.5 cents -> 8057
    assert approved["reimbursement_cents"] == "8057"
    assert expense_for(box, log["id"])[0]["amount_cents"] == "8057"


def test_a_year_with_no_rate_is_refused_by_name(box):
    log = ok(trip(box, vehicle(box), day="2024-02-02"))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "submitted"}))
    assert "no mileage rate for 2024" in refused(
        box.call("mia", "PUT", f"{LOGS}/{log['id']}", {"status": "approved"}), 409)


def test_nobody_approves_their_own_trip(box):
    log = ok(trip(box, vehicle(box)))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "submitted"}))
    refused(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "approved"}), 403)


def test_an_approval_below_the_hook_must_carry_the_years_rate(box):
    log = ok(trip(box, vehicle(box)))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "submitted"}))
    with pytest.raises(object_records.CheckRefusedError, match="rate_hundredths_cent"):
        object_records.update_collection_record(
            "mileage_logs", log["id"], {"status": "approved", "rate_year": "2025",
                                        "rate_hundredths_cent": "9900", "reimbursement_cents": "12177"},
            base_dir=box.data_dir, roots=[box.objects_dir])


def test_editing_the_rate_restates_nothing_already_approved(box):
    log = ok(trip(box, vehicle(box)))["record"]
    ok(approve(box, log["id"]))
    rates = ok(box.call("fin", "GET", "/collections/mileage_rates/records?year=2025"))["records"]
    ok(box.call("fin", "PUT", f"/collections/mileage_rates/records/{rates[0]['id']}",
                {"rate_hundredths_cent": 7250}))
    again = ok(box.call("ann", "GET", f"{LOGS}/{log['id']}"))["record"]
    assert again["reimbursement_cents"] == "8610"
    code, body = box.call("mia", "PUT", f"{LOGS}/{log['id']}", {"miles": 200})
    assert code == 409 and body["code"] == "record_locked"


def test_a_business_vehicles_trip_is_evidence_and_reimburses_nothing(box):
    van = vehicle(box, ownership="business", name="the van")
    log = ok(trip(box, van, start=5, end=55))["record"]
    approved = ok(approve(box, log["id"]))["record"]
    assert (approved["reimbursement_cents"], approved["rate_hundredths_cent"]) == ("0", str(RATE_2025))
    assert expense_for(box, log["id"]) == []


def test_rejecting_an_approved_trip_rejects_its_expense_and_the_books_reverse(box, monkeypatch):
    for key, value in (("expenses.journal.expense_account", "acct-x"),
                       ("expenses.journal.reimbursable_account", "acct-owed")):
        ok(box.call("admin", "POST", "/collections/app_settings/records", {"key": key, "value": value}))
    for account_id, kind in (("acct-x", "expense"), ("acct-owed", "liability")):
        ok(box.call("admin", "POST", "/collections/fin_accounts/records",
                    {"id": account_id, "name": account_id, "account_type": kind}))
    monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    roots = [box.objects_dir]
    assert object_change_dispatch.dispatch_pending(base_dir=box.data_dir, roots=roots)["processed"] == 0

    log = ok(trip(box, vehicle(box)))["record"]
    ok(approve(box, log["id"]))
    _replay(box)                                     # the expense's own created event books it
    [expense] = expense_for(box, log["id"])
    journals = ok(box.call("admin", "GET", "/collections/fin_journals/records?limit=100"))["records"]
    assert [j["generated_from"] for j in journals] == [f"expenses/{expense['id']}"]

    ok(box.call("mia", "PUT", f"{LOGS}/{log['id']}", {"status": "rejected"}))
    _replay(box)
    assert expense_for(box, log["id"])[0]["status"] == "rejected"
    journals = ok(box.call("admin", "GET", "/collections/fin_journals/records?limit=100"))["records"]
    assert sorted(j["generated_from"].split(":")[0] for j in journals) == [
        f"expenses/{expense['id']}", "reversal"]


def _replay(box):
    for _ in range(8):
        outcome = object_change_dispatch.dispatch_pending(base_dir=box.data_dir, roots=[box.objects_dir])
        assert outcome["errors"] == 0, outcome["results"]
        if not outcome["processed"]:
            return
    raise AssertionError("change dispatch never went quiet")


def test_who_may_do_what_with_trips_vehicles_and_rates(box):
    car = vehicle(box)
    log = ok(trip(box, car))["record"]
    assert ok(box.call("bob", "GET", LOGS))["total"] == 0
    assert ok(box.call("mia", "GET", LOGS))["total"] == 1
    assert ok(box.call("fin", "GET", LOGS))["total"] == 1
    refused(box.call("fin", "PUT", f"{LOGS}/{log['id']}", {"notes": "x"}), 403)
    ok(box.call("ann", "DELETE", f"{LOGS}/{log['id']}"))            # a draft is a note to self
    log = ok(trip(box, car))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "submitted"}))
    refused(box.call("ann", "DELETE", f"{LOGS}/{log['id']}"), 403)   # a claim is not
    refused(box.call("ann", "DELETE", f"/collections/vehicles/records/{car}"), 403)
    assert ok(box.call("ann", "GET", "/collections/mileage_rates/records"))["total"] == 2
    rate_id = ok(box.call("ann", "GET", "/collections/mileage_rates/records"))["records"][0]["id"]
    refused(box.call("ann", "PUT", f"/collections/mileage_rates/records/{rate_id}",
                     {"rate_hundredths_cent": 9999}), 403)
    refused(box.call("mia", "POST", "/collections/mileage_rates/records", {
        "year": 2026, "rate_hundredths_cent": 1, "source_url": "x", "source_date": "2026-01-01",
        "owner_id": "mia"}), 403)
    code, body = box.call("fin", "POST", "/collections/mileage_rates/records", {
        "year": 2025, "rate_hundredths_cent": 1, "source_url": "x", "source_date": "2026-01-01",
        "owner_id": "fin"})
    assert code == 409 and body["code"] == "unique_violation"


def test_submitted_mileage_is_a_queue_for_the_approver(box):
    log = ok(trip(box, vehicle(box)))["record"]
    ok(box.call("ann", "PUT", f"{LOGS}/{log['id']}", {"status": "submitted"}))
    attention = {row["id"]: row for row in ok(box.call("mia", "GET", "/objects/action_nav_entries"))["attention"]}
    assert attention["mileage_to_approve"]["count"] == 1
    assert attention["mileage_to_approve"]["detail"] == "123 miles awaiting approval"


def test_two_overlapping_trips_written_at_once_cannot_both_land(box):
    """The overlap rule is a locked check, so it holds under a race a hook
    (advisory, before the lock) could not close: eight writers each try to
    claim the same odometer range at the same moment; one lands."""
    import threading

    car = vehicle(box)
    barrier = threading.Barrier(8)
    outcomes = []

    def claim(index):
        row = {"vehicle_id": car, "trip_date": "2025-04-03", "start_odometer": "100",
               "end_odometer": str(150 + index), "miles": str(50 + index), "from_place": "A",
               "to_place": "B", "business_purpose": "Race", "owner_id": "ann"}
        barrier.wait()
        try:
            object_records.create_collection_record("mileage_logs", row, base_dir=box.data_dir,
                                                    roots=[box.objects_dir])
            outcomes.append("written")
        except object_records.CheckRefusedError:
            outcomes.append("refused")

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["refused"] * 7 + ["written"]
    assert ok(box.call("ann", "GET", LOGS))["total"] == 1
