"""The fringe-benefit register: recorded by finance, handed to payroll, computed by nobody here.

A non-cash benefit an employee received -- personal use of the company car,
a gift card -- is pay the payroll provider has to know about. The box's job
is to keep the register and hand it over intact; valuing a benefit and
withholding on it are the provider's and the accountant's. So: finance and
admins only (it is pay information about named people), `taxable` has no
default (somebody has to decide), and the export is the rows as recorded.

Through the real ASGI app, enforcement on: fin (role:finance), mia
(role:manager), ann (an employee).
"""

from __future__ import annotations

import csv
import io

import pytest

import object_records
from scripts.try_package import Sandbox

RECORDS = "/collections/fringe_benefits/records"
EXPORT = "/objects/action_fringe_export"


@pytest.fixture
def box():
    with Sandbox(["app-nav", "app-settings", "app-finance"]) as sandbox:
        sandbox.add_user("ann")
        sandbox.add_user("mia", roles=["manager"])
        sandbox.add_user("fin", roles=["finance"])
        yield sandbox


def ok(answer, status=(200, 201)):
    code, body = answer
    assert code in (status if isinstance(status, tuple) else (status,)), body
    return body


def benefit(**fields):
    return {"employee_id": "E-104", "employee_name": "Ann Smith",
            "benefit_type": "company_vehicle_personal_use", "period_start": "2025-01-01",
            "period_end": "2025-12-31", "value_cents": 184250, "taxable": "yes",
            "valuation_method": "cents-per-mile: 2,632 personal miles",
            "source": "mileage log totals for the van, 2025", "owner_id": "fin", **fields}


def test_finance_records_a_benefit_and_must_say_whether_it_is_taxable(box):
    ok(box.call("fin", "POST", RECORDS, benefit()))
    code, body = box.call("fin", "POST", RECORDS, {k: v for k, v in benefit().items() if k != "taxable"})
    assert code == 400 and "taxable" in body["error"]
    code, body = box.call("fin", "POST", RECORDS, benefit(taxable="maybe"))
    assert code == 400


def test_a_period_that_ends_before_it_starts_is_refused_for_every_writer(box):
    code, body = box.call("fin", "POST", RECORDS, benefit(period_start="2025-06-01", period_end="2025-05-31"))
    # over the API the hook answers first, with the check's own sentence
    assert code == 409 and "ends (2025-05-31) before it starts" in body["error"]
    with pytest.raises(object_records.CheckRefusedError):
        object_records.create_collection_record(
            "fringe_benefits", benefit(period_start="2025-06-01", period_end="2025-05-31"),
            base_dir=box.data_dir, roots=[box.objects_dir])


def test_only_finance_and_admins_see_or_touch_the_register(box):
    record = ok(box.call("fin", "POST", RECORDS, benefit()))["record"]
    for who in ("ann", "mia"):
        code, body = box.call(who, "GET", RECORDS)
        assert code == 403 or body.get("total") == 0, body
        assert box.call(who, "GET", f"{RECORDS}/{record['id']}")[0] in (403, 404)
        assert box.call(who, "POST", RECORDS, benefit(owner_id=who))[0] == 403
        assert box.call(who, "GET", EXPORT)[0] == 403
    assert ok(box.call("admin", "GET", RECORDS))["total"] == 1
    assert box.call("fin", "DELETE", f"{RECORDS}/{record['id']}")[0] == 403
    assert box.call("anon", "GET", EXPORT)[0] in (401, 403)


def test_the_recorder_loses_the_register_when_they_leave_finance(box):
    """The owner fallback would have kept it readable to whoever created the row."""
    box.add_user("ex", roles=["finance"])
    record = ok(box.call("ex", "POST", RECORDS, benefit(owner_id="ex")))["record"]
    import object_identity
    object_identity.set_user_roles("ex", [], base_dir=box.data_dir)
    assert box.call("ex", "GET", f"{RECORDS}/{record['id']}")[0] in (403, 404)
    assert box.call("ex", "PUT", f"{RECORDS}/{record['id']}", {"value_cents": 1})[0] in (403, 404)


def test_the_export_hands_over_the_rows_as_recorded(box):
    ok(box.call("fin", "POST", RECORDS, benefit()))
    ok(box.call("fin", "POST", RECORDS, benefit(
        employee_id="E-107", employee_name="Bo Diaz", benefit_type="gift_card_or_cash_equivalent",
        period_start="2025-12-15", period_end="2025-12-15", value_cents=5000, taxable="yes",
        valuation_method="face value", source="=HYPERLINK(\"x\")")))
    ok(box.call("fin", "POST", RECORDS, benefit(
        employee_id="E-108", employee_name="Cy Ng", benefit_type="de_minimis",
        period_start="2024-12-20", period_end="2024-12-20", value_cents=2500, taxable="no")))
    body = ok(box.call("fin", "GET", EXPORT + "?from=2025-01-01&to=2025-12-31"))
    assert body["count"] == 2
    assert (body["total_value_cents"], body["taxable_value_cents"]) == (189250, 189250)
    assert [row["employee_id"] for row in body["rows"]] == ["E-104", "E-107"]
    assert body["rows"][0]["value_cents"] == "184250"
    code, text = box.call("fin", "GET", EXPORT + "?from=2025-01-01&to=2025-12-31&format=csv")
    assert code == 200
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [r["value_cents"] for r in rows] == ["184250", "5000"]
    assert rows[1]["source"].startswith("'=")           # a formula is not run by the spreadsheet
    assert ok(box.call("admin", "GET", EXPORT))["count"] == 3
