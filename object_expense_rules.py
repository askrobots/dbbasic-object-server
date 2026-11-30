"""Expense substantiation, mileage and fringe-benefit arithmetic -- pure.

No I/O, no clock, no data directory (AGENTS.md "pure logic at the root"):
the package objects in app-finance read the rows and call these, so the
early answer a hook gives and the locked answer a check gives are the same
function and cannot drift (docs/validation-and-logic.md, "Locked checks").

What this encodes, and what it deliberately does not:

- **Rates and thresholds are data.** Nothing here knows that a client meal
  is 50% deductible, that receipts start at $75, or what the IRS mileage
  rate was in any year. Those live in `expense_categories` and
  `mileage_rates`, rows an operator maintains with the source beside the
  number. A constant here would be wrong the year it changes and silent
  about being wrong.
- **Stamped, never re-derived.** The requirements and deductible share an
  expense was judged by are copied onto it (docs/logic-decisions.md #1), so
  editing a category next year restates nothing that was approved this
  year. `category_stamps` is the one function that computes them, and the
  check refuses a stamp that disagrees with it at the moment it matters.
- **Integer money, rounded half-up once** (#10). A deductible share is
  `amount * bps / 10000`; a mileage reimbursement is `miles * rate / 100`
  with the rate in hundredths of a cent. No float touches either.
- **Not tax advice.** The report says what the operator's categories said;
  whether that is what the law says is a question for an accountant.
"""

from __future__ import annotations

import csv
import io
from typing import Any, Iterable, Mapping

BPS_WHOLE = 10_000
STAMP_FIELDS = ("receipt_required", "purpose_required", "attendees_required",
                "deductible_bps", "deductible_cents")
ON_THE_BOOKS = ("approved", "billed")
PERIODS = ("month", "quarter", "year")


def text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def truthy(value: Any) -> bool:
    return text(value).lower() in ("true", "1", "yes", "on")


def whole(value: Any, *, field: str = "value") -> int:
    """A stored integer cell as an int. Raises ValueError on anything else:
    a rule that cannot read its input must not guess it (fail closed)."""
    cell = text(value)
    if not cell or not cell.lstrip("-").isdigit():
        raise ValueError(f"{field} is not a whole number: {cell!r}")
    return int(cell)


def optional_whole(value: Any, *, field: str = "value") -> int | None:
    return None if text(value) == "" else whole(value, field=field)


def half_up(numerator: int, denominator: int) -> int:
    """numerator / denominator rounded half-up, for non-negative numerators."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator < 0:
        raise ValueError("a share of a negative amount is not defined here")
    return (numerator + denominator // 2) // denominator


def bps_share(amount_cents: int, bps: int) -> int:
    """The `bps` basis-point share of an amount, half-up, once. 5000 is half."""
    if not 0 <= bps <= BPS_WHOLE:
        raise ValueError(f"basis points must be 0..{BPS_WHOLE}, got {bps}")
    return half_up(amount_cents * bps, BPS_WHOLE)


# --- expenses -----------------------------------------------------------------

def blank_stamps() -> dict[str, str]:
    """What an expense with no category carries: nothing claimed."""
    return {name: "" for name in STAMP_FIELDS}


def receipt_required(category: Mapping[str, Any], amount_cents: int) -> bool:
    """`receipt_required_over_cents` blank: never; otherwise strictly over it.

    "Over" is literal: a threshold of 7499 requires a receipt from $75.00.
    0 requires one for every positive amount."""
    threshold = optional_whole(category.get("receipt_required_over_cents"),
                               field="receipt_required_over_cents")
    return threshold is not None and amount_cents > threshold


def category_stamps(category: Mapping[str, Any], amount_cents: Any) -> dict[str, str]:
    """The stamps an expense of this amount in this category carries, as the
    strings the record layer stores. Raises ValueError when the category's
    own numbers cannot be read -- a check then refuses rather than stamps."""
    amount = whole(amount_cents, field="amount_cents")
    bps = whole(category.get("deductible_bps"), field="deductible_bps")
    deductible = bps_share(amount, bps)
    return {
        "receipt_required": "true" if receipt_required(category, amount) else "false",
        "purpose_required": "true" if truthy(category.get("requires_business_purpose")) else "false",
        "attendees_required": "true" if truthy(category.get("requires_attendees")) else "false",
        "deductible_bps": str(bps),
        "deductible_cents": str(deductible),
    }


def stamps_of(record: Mapping[str, Any]) -> dict[str, str]:
    return {name: text(record.get(name)) for name in STAMP_FIELDS}


def judged_fields() -> tuple[str, ...]:
    """The fields whose change makes the stamps a question again."""
    return ("category_id", "amount_cents") + STAMP_FIELDS


def stamps_are_judged(record: Mapping[str, Any], existing: Mapping[str, Any] | None) -> bool:
    """Whether this write must carry stamps that agree with the category now.

    On a create: always. On an update: when the category, the amount or a
    stamp changes, or when the expense moves INTO submitted or approved --
    the two moments the requirements are about. Not when an approved
    expense moves on to billed or back to rejected: it was judged when it
    was approved, and a category edited since must not block its billing or
    its rejection (both would be a later policy restating an earlier act).
    """
    if existing is None:
        return True
    for name in judged_fields():
        if text(record.get(name)) != text(existing.get(name)):
            return True
    now = text(record.get("status")) or "draft"
    was = text(existing.get("status")) or "draft"
    return now != was and now in ("submitted", "approved")


def stamp_mismatch(record: Mapping[str, Any], category: Mapping[str, Any] | None) -> str:
    """"" when the record's stamps are what its category says now, else a
    sentence naming the first field that disagrees. `category` None means
    the record names none, and then every stamp must be blank."""
    if category is None:
        wanted = blank_stamps()
    else:
        wanted = category_stamps(category, record.get("amount_cents"))
    have = stamps_of(record)
    for name in STAMP_FIELDS:
        if have[name] != wanted[name]:
            return (f"{name} is {have[name] or 'blank'!r} but the category says "
                    f"{wanted[name] or 'blank'!r}")
    return ""


def substantiation_gaps(expense: Mapping[str, Any]) -> list[str]:
    """What an expense on the books lacks to stand up on its own: the
    receipt, purpose and attendees its stamps required, an approver, and a
    category to say how much of it is deductible. A machine-made expense
    (mileage) carries its evidence in the record it was generated from."""
    gaps: list[str] = []
    generated = text(expense.get("generated_from"))
    has_receipt = bool(text(expense.get("receipt_scan_id"))) or generated.startswith("mileage_logs/")
    if not text(expense.get("category_id")):
        gaps.append("category")
    if truthy(expense.get("receipt_required")) and not has_receipt:
        gaps.append("receipt")
    if truthy(expense.get("purpose_required")) and not text(expense.get("business_purpose")):
        gaps.append("business_purpose")
    if truthy(expense.get("attendees_required")) and not text(expense.get("attendees")):
        gaps.append("attendees")
    if not text(expense.get("approved_by")):
        gaps.append("approval")
    return gaps


def period_of(day: str, period: str) -> str:
    """'2025-05-17' as '2025-05', '2025-Q2' or '2025'."""
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    day = text(day)
    if len(day) < 10 or day[4] != "-" or day[7] != "-":
        raise ValueError(f"not a date: {day!r}")
    if period == "year":
        return day[:4]
    if period == "month":
        return day[:7]
    return f"{day[:4]}-Q{(int(day[5:7]) - 1) // 3 + 1}"


def _bucket() -> dict[str, int]:
    return {"count": 0, "amount_cents": 0, "deductible_cents": 0,
            "nondeductible_cents": 0, "unclassified_cents": 0}


def _add(bucket: dict[str, int], amount: int, deductible: int | None) -> None:
    bucket["count"] += 1
    bucket["amount_cents"] += amount
    if deductible is None:
        bucket["unclassified_cents"] += amount
    else:
        bucket["deductible_cents"] += deductible
        bucket["nondeductible_cents"] += amount - deductible


def deduction_report(expenses: Iterable[Mapping[str, Any]],
                     categories: Mapping[str, Mapping[str, Any]],
                     *, period: str = "month", start: str = "", end: str = "") -> dict[str, Any]:
    """Deductible and non-deductible totals per period and category.

    Only expenses on the books (approved, billed) inside [start, end] by
    `incurred_on`. The deductible share is the STAMP -- what the category
    said when the expense was approved -- never the category's number
    today. An expense with no category (or no stamp) is `unclassified`: its
    amount is reported, its deductibility is not guessed. Every row's
    deductible + non-deductible + unclassified equals its amount.
    """
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    cells: dict[tuple[str, str], dict[str, int]] = {}
    by_category: dict[str, dict[str, int]] = {}
    by_period: dict[str, dict[str, int]] = {}
    totals = _bucket()
    gaps = []
    for expense in expenses:
        if text(expense.get("status")) not in ON_THE_BOOKS:
            continue
        day = text(expense.get("incurred_on"))
        if (start and day < start) or (end and day > end):
            continue
        amount = whole(expense.get("amount_cents"), field="amount_cents")
        category_id = text(expense.get("category_id"))
        stamped = text(expense.get("deductible_cents"))
        deductible = int(stamped) if category_id and stamped.isdigit() else None
        key = (period_of(day, period), category_id)
        for bucket in (cells.setdefault(key, _bucket()),
                       by_category.setdefault(category_id, _bucket()),
                       by_period.setdefault(key[0], _bucket()),
                       totals):
            _add(bucket, amount, deductible)
        missing = substantiation_gaps(expense)
        if missing:
            gaps.append({"expense_id": text(expense.get("id")), "incurred_on": day,
                         "amount_cents": amount, "missing": missing})

    def name(category_id: str) -> str:
        if not category_id:
            return "(no category)"
        return text((categories.get(category_id) or {}).get("name")) or category_id

    rows = [{"period": p, "category_id": c, "category": name(c), **cells[(p, c)]}
            for p, c in sorted(cells)]
    return {
        "period": period, "from": start, "to": end,
        "rows": rows,
        "by_category": [{"category_id": c, "category": name(c), **by_category[c]}
                        for c in sorted(by_category)],
        "by_period": [{"period": p, **by_period[p]} for p in sorted(by_period)],
        "totals": totals,
        "gaps": sorted(gaps, key=lambda g: (g["incurred_on"], g["expense_id"])),
    }


REPORT_CSV_COLUMNS = ("period", "category_id", "category", "count", "amount_cents",
                      "deductible_cents", "nondeductible_cents", "unclassified_cents")


def report_csv(report: Mapping[str, Any]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(REPORT_CSV_COLUMNS)
    for row in report.get("rows", []):
        writer.writerow([_csv_safe(row.get(column, "")) if isinstance(row.get(column), str)
                         else row.get(column, "") for column in REPORT_CSV_COLUMNS])
    return out.getvalue()


# --- mileage ------------------------------------------------------------------

def odometer_miles(start: Any, end: Any) -> int | None:
    """end - start, or None when neither reading was given. Raises ValueError
    when only one was, or when end is not past start: a trip that ends
    before it began is a typo, and a zero-mile trip reimburses nothing."""
    first = optional_whole(start, field="start_odometer")
    last = optional_whole(end, field="end_odometer")
    if first is None and last is None:
        return None
    if first is None or last is None:
        raise ValueError("give both odometer readings, or neither and the miles")
    if first < 0:
        raise ValueError("an odometer reading is not negative")
    if last <= first:
        raise ValueError(f"the end reading ({last}) must be greater than the start ({first})")
    return last - first


def overlapping_log(log: Mapping[str, Any], others: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The first other live log on the same vehicle whose odometer range
    overlaps this one's, or None. Ranges are half-open: a trip may start at
    the reading the last one ended on. Rejected logs and logs without both
    readings occupy no range."""
    if odometer_miles(log.get("start_odometer"), log.get("end_odometer")) is None:
        return None
    start = whole(log.get("start_odometer"))
    end = whole(log.get("end_odometer"))
    vehicle = text(log.get("vehicle_id"))
    for other in others:
        if text(other.get("id")) == text(log.get("id")):
            continue
        if text(other.get("vehicle_id")) != vehicle or text(other.get("status")) == "rejected":
            continue
        try:
            if odometer_miles(other.get("start_odometer"), other.get("end_odometer")) is None:
                continue
        except ValueError:
            continue
        o_start, o_end = whole(other.get("start_odometer")), whole(other.get("end_odometer"))
        if start < o_end and o_start < end:
            return other
    return None


def mileage_reimbursement(miles: int, rate_hundredths: int) -> int:
    """Cents owed for `miles` at a rate in hundredths of a cent per mile
    (7000 is 70 cents a mile; 6550 is 65.5), half-up once."""
    if miles < 0 or rate_hundredths < 0:
        raise ValueError("miles and rate are not negative")
    return half_up(miles * rate_hundredths, 100)


def rate_for_year(rates: Iterable[Mapping[str, Any]], year: str) -> Mapping[str, Any] | None:
    """The operator's business-mileage rate row for a calendar year."""
    matches = [row for row in rates if text(row.get("year")) == text(year)]
    if len(matches) > 1:
        raise ValueError(f"more than one mileage rate for {year}")
    return matches[0] if matches else None


# --- fringe benefits ----------------------------------------------------------

FRINGE_EXPORT_COLUMNS = ("id", "employee_id", "employee_name", "benefit_type",
                         "period_start", "period_end", "value_cents", "taxable",
                         "valuation_method", "source", "notes")


def fringe_export_rows(rows: Iterable[Mapping[str, Any]], *, start: str = "", end: str = "") -> list[dict[str, str]]:
    """The register rows whose period overlaps [start, end], in a stable
    order, with exactly the export columns. Values are handed over as
    recorded; nothing is computed (the payroll provider withholds)."""
    picked = []
    for row in rows:
        p_start, p_end = text(row.get("period_start")), text(row.get("period_end"))
        if end and p_start and p_start > end:
            continue
        if start and p_end and p_end < start:
            continue
        picked.append({column: text(row.get(column)) for column in FRINGE_EXPORT_COLUMNS})
    return sorted(picked, key=lambda r: (r["employee_id"], r["period_start"], r["benefit_type"], r["id"]))


def fringe_csv(rows: Iterable[Mapping[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(FRINGE_EXPORT_COLUMNS)
    for row in rows:
        writer.writerow([_csv_safe(row.get(column, "")) for column in FRINGE_EXPORT_COLUMNS])
    return out.getvalue()


def _csv_safe(value: str) -> str:
    """A cell a spreadsheet would run as a formula is prefixed with a quote
    (the CSV-injection guard): the export is opened by payroll staff."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value
