"""action_expense_report -- deductible and non-deductible spending, by period and category.

GET /objects/action_expense_report?from=2025-01-01&to=2025-12-31&period=month|quarter|year
    [&format=csv]

Why an object and not a declared rollup. A rollup sums one field of a
child into its parent; this is a fold over expenses grouped by two keys
(the period of `incurred_on`, the category), restricted to the rows on the
books, and split three ways. That is a loop, and configuration never gets
loops (docs/package-authoring.md, "What can't be declared"). The
arithmetic is object_expense_rules.deduction_report, pure and tested by
hand; this object only reads and gates.

What it sums is the STAMP. Each expense carries the deductible share its
category said when it was approved (deductible_bps, deductible_cents), so
this year's report does not change because somebody edited a category
next spring (docs/logic-decisions.md #1). An expense with no category is
reported as `unclassified`: its amount is counted, its deductibility is
not guessed. `gaps` lists every expense on the books that lacks what its
stamps required, an approver, or a category -- the list to clear before
an accountant asks.

Who sees what: the rows the caller may read through the record API, asked
of the same engine (object_access.Access.visible). A claimant gets a
report of their own spending; role:manager and role:finance, who read
every expense under the shipped rules, get the company's; anonymous is
refused. This object reads storage directly, so it is the only gate in
front of these numbers and it asks.

Not tax advice, and the answer says so: the percentages are the
operator's data, and whether they are right is a question for an
accountant.
"""

import os
import re

import object_access
import object_collections
import object_expense_rules as rules
import object_records

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NOTE = ("Deductible shares are what this box's expense categories said when each "
        "expense was approved -- operator data, not a ruling. Check with your accountant; "
        "this is not tax advice.")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def GET(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not (access.signed_in or access.is_admin):
        return {"status": 401, "error": "Sign in to see an expense report."}

    start = rules.text(request.get("from"))
    end = rules.text(request.get("to"))
    for name, value in (("from", start), ("to", end)):
        if value and not _DATE.match(value):
            return {"status": 400, "error": f"{name} must be YYYY-MM-DD"}
    period = rules.text(request.get("period")) or "month"
    if period not in rules.PERIODS:
        return {"status": 400, "error": f"period must be one of {', '.join(rules.PERIODS)}"}

    try:
        expenses = object_records.read_collection_records("expenses", base_dir=base)
    except object_collections.CollectionNotFoundError:
        expenses = []
    try:
        # access: categories are policy every signed-in user reads (app-finance rules); only names are shown
        categories = {row.get("id"): row for row in
                      access.fenced("expense_categories", object_records.read_collection_records("expense_categories", base_dir=base))}
    except object_collections.CollectionNotFoundError:
        categories = {}
    # Anything else raised above is an unreadable ledger: the platform
    # answers it as a failed execution, never as an empty report.

    mine = access.visible("expenses", expenses)
    try:
        report = rules.deduction_report(mine, categories, period=period, start=start, end=end)
    except ValueError as exc:
        return {"status": 409, "error": f"An expense on the books cannot be read: {exc}"}

    if rules.text(request.get("format")).lower() == "csv":
        return {"status": 200, "content_type": "text/csv; charset=utf-8",
                "body": rules.report_csv(report)}
    return {"ok": True, **report, "note": NOTE}


POST = GET
