"""action_fringe_export -- the fringe-benefit register, as a payroll provider takes it.

GET /objects/action_fringe_export?from=2025-01-01&to=2025-12-31[&format=csv]

Hands over what finance recorded, row for row, for the benefits whose
period overlaps [from, to]: employee, benefit, period, value in cents,
taxable yes/no, how it was valued and from what. It computes nothing --
no withholding, no grossing-up, no valuation. Those are the payroll
provider's and the accountant's, and a number this box made up would be
handed on looking exactly like one finance determined.

Who may run it: role:finance and admins (the execute rule), and the object
asks again before reading, because it reads storage directly and is the
only gate in front of pay information about named people: the caller must
be an admin or read every row of the register whole
(object_access.Access.reads_every_row) -- an own-rows grant is not enough
for an export that is everybody's rows.

CSV cells that a spreadsheet would run as a formula are prefixed with a
quote (object_expense_rules.fringe_csv): payroll staff open these.
"""

import os
import re

import object_access
import object_collections
import object_expense_rules as rules
import object_records

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def GET(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not (access.is_admin or access.reads_every_row("fringe_benefits")):
        return {"status": 403, "error": "The fringe-benefit register is for finance and admins."}
    start = rules.text(request.get("from"))
    end = rules.text(request.get("to"))
    for name, value in (("from", start), ("to", end)):
        if value and not _DATE.match(value):
            return {"status": 400, "error": f"{name} must be YYYY-MM-DD"}
    try:
        rows = object_records.read_collection_records("fringe_benefits", base_dir=base)
    except object_collections.CollectionNotFoundError:
        rows = []
    picked = rules.fringe_export_rows(rows, start=start, end=end)
    if rules.text(request.get("format")).lower() == "csv":
        return {"status": 200, "content_type": "text/csv; charset=utf-8",
                "body": rules.fringe_csv(picked)}
    return {"ok": True, "from": start, "to": end, "count": len(picked),
            "total_value_cents": sum(int(row["value_cents"] or 0) for row in picked),
            "taxable_value_cents": sum(int(row["value_cents"] or 0) for row in picked
                                       if row["taxable"] == "yes"),
            "columns": list(rules.FRINGE_EXPORT_COLUMNS), "rows": picked,
            "note": ("Values are as finance recorded them; nothing here computes payroll or "
                     "withholding. Check with your accountant.")}


POST = GET
