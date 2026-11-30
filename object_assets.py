"""Fixed assets and losses: depreciation arithmetic, and the pass that books
what packages/app-assets' register says.

Two halves, kept apart on purpose (AGENTS.md section 5, "pure logic at the
root, I/O in packages" -- with object_finance's exception: the composer
reads and writes, because three objects need the same sequence):

PURE (no I/O, no clock): component_amounts, book_schedule, tax_schedule,
disposal_result, disposal_lines. They take rows and integers and return
integers. Every amount is integer cents (doctrine #10); the only division
is integer division with an explicit rounding rule, so a schedule computed
twice, on two machines, in two years, is the same schedule.

I/O: books_pass_for_asset, books_pass_for_loss, run_register. They read the
register (fixed_assets, asset_work, asset_disposals, loss_events) and the
books, and compose journals through object_finance.compose_posted_journal,
which owns idempotency (generated_from, declared unique on fin_journals and
checked inside the write lock) and the closed-period policy (a date in a
closed period books on the first open day, flagged for review). Callers own
nothing but WHEN: the daily schedule, the on-demand action, an event
handler -- all three call the same function, and a replay of any of them
posts nothing twice.

Decisions an accountant would ask about, stated once here and in
docs/assets-and-losses.md:

- Full-month convention. An asset (or an improvement) depreciates for the
  whole month it is placed in service, and not at all for the month it is
  disposed of. Simple, and the month count comes out right: a 60-month life
  is 60 journals. Mid-month and half-year conventions are tax conventions;
  they are not modelled.
- Straight line spreads (cost - salvage) over the life in whole cents: month
  k books floor(base*k/life) - floor(base*(k-1)/life), so the cents left by
  the division fall into the months where the running total crosses them
  and the last month lands EXACTLY on salvage. No drift, no plug.
- Declining balance books round(NBV * rate / life) each month (rate in basis
  points: 20000 is "double declining"), switching to straight line over the
  remaining months when that is larger, never below salvage, and the last
  month of the life books whatever is left above salvage.
- An improvement is its own component: its cost starts depreciating in the
  month it was performed, over its own life (blank: the asset's remaining
  book life, at least one month), same method, no salvage of its own. The
  asset's salvage stays the floor for the asset as a whole.
- What is booked each month is the SCHEDULE's running total minus what the
  books already hold for this asset. A late-recorded improvement is caught
  up in the next unbooked month instead of rewriting a posted one (money
  moves, it does not mutate -- doctrine #3); a depreciation journal somebody
  reversed by hand is caught up the same way.
- Tax depreciation is never booked. The tax columns are data (a method, a
  life, a salvage) and a simple method computed from them, or amounts an
  operator typed from the accountant's figures. MACRS tables, Section 179,
  bonus depreciation and conventions are not implemented and must not be
  guessed at here: ask your accountant.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Iterable

import object_collections
import object_finance
import object_records

BOOK_METHODS = ("straight_line", "declining", "none")
TAX_METHODS = ("none", "straight_line", "declining", "operator_entered")
DEFAULT_DECLINING_RATE_BPS = 20000

# Kinds of disposal whose loss must be an APPROVED loss event before the
# books take it: somebody other than the reporter has seen the evidence.
DISPOSALS_NEEDING_APPROVAL = ("theft", "casualty")

ACTOR = "object_assets"


# === small parsers ==========================================================

def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _cents(value: Any) -> int:
    """Integer cents from a stored cell; blank is 0. object_finance.to_cents
    is the ledger's one defensive parser (it floors a stray fraction)."""
    return object_finance.to_cents(value)


def _count(value: Any) -> int:
    text = _text(value)
    if not text:
        return 0
    try:
        return int(text)
    except ValueError:
        return 0


# === months =================================================================

def month_of(date_text: Any) -> str:
    """'2026-03' for '2026-03-14' (or a datetime); '' when there is no date."""
    text = _text(date_text)[:10]
    try:
        day = _dt.date.fromisoformat(text)
    except ValueError:
        return ""
    return f"{day.year:04d}-{day.month:02d}"


def month_index(month: str) -> int:
    year, mon = month.split("-")
    return int(year) * 12 + int(mon) - 1


def month_from_index(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_end(month: str) -> str:
    index = month_index(month) + 1
    first_of_next = _dt.date(index // 12, index % 12 + 1, 1)
    return (first_of_next - _dt.timedelta(days=1)).isoformat()


# === pure: one component ====================================================

def component_amounts(cost: int, salvage: int, life_months: int, method: str,
                      rate_bps: int = DEFAULT_DECLINING_RATE_BPS) -> list[int]:
    """Monthly depreciation of one component, month 1 first, in cents.

    Never books below salvage; the amounts sum to exactly max(0, cost -
    salvage) for both methods. A method of "none" (land, a work of art) or
    a component with nothing above salvage depreciates nothing.
    """
    cost, salvage, life = int(cost), int(salvage), int(life_months)
    base = cost - salvage
    if method == "none" or life <= 0 or base <= 0:
        return []
    if method == "straight_line":
        amounts, before = [], 0
        for month in range(1, life + 1):
            through = base * month // life
            amounts.append(through - before)
            before = through
        return amounts
    if method == "declining":
        rate = int(rate_bps) if int(rate_bps or 0) > 0 else DEFAULT_DECLINING_RATE_BPS
        amounts, book_value = [], cost
        denominator = 10000 * life
        for month in range(1, life + 1):
            above_salvage = book_value - salvage
            if above_salvage <= 0:
                amounts.append(0)
                continue
            if month == life:
                amount = above_salvage
            else:
                # round half up, integers only
                declining = (book_value * rate * 2 + denominator) // (2 * denominator)
                remaining = life - month + 1
                straight = (above_salvage * 2 + remaining) // (2 * remaining)
                amount = min(max(declining, straight), above_salvage)
            amounts.append(amount)
            book_value -= amount
        return amounts
    raise ValueError(f"unknown depreciation method {method!r}")


# === pure: the asset's book schedule =======================================

def _components(asset: dict, improvements: Iterable[dict], *, life_key: str,
                salvage_key: str) -> list[dict]:
    start = month_of(asset.get("placed_in_service_on"))
    if not start:
        return []
    life = _count(asset.get(life_key))
    components = [{
        "source": f"fixed_assets/{_text(asset.get('id'))}",
        "label": "Original cost",
        "start": start,
        "cost": _cents(asset.get("cost_cents")),
        "salvage": _cents(asset.get(salvage_key)),
        "life": life,
    }]
    ordered = sorted(improvements, key=lambda row: (_text(row.get("performed_on")),
                                                    _text(row.get("id"))))
    for work in ordered:
        work_start = month_of(work.get("performed_on"))
        if not work_start:
            continue
        own_life = _count(work.get("life_months"))
        if own_life <= 0:
            elapsed = month_index(work_start) - month_index(start)
            own_life = max(1, life - elapsed)
        components.append({
            "source": f"asset_work/{_text(work.get('id'))}",
            "label": _text(work.get("description")) or "Improvement",
            "start": work_start,
            "cost": _cents(work.get("amount_cents")),
            "salvage": 0,
            "life": own_life,
        })
    return components


def book_schedule(asset: dict, improvements: Iterable[dict] = (),
                  disposed_on: str = "") -> dict:
    """The book depreciation schedule: one row per month with depreciation.

    `improvements`: the asset_work rows (treatment=improvement) to include.
    `disposed_on`: no depreciation in or after the month of disposal.

    Rows: {month, period_end, amount_cents, accumulated_cents,
    cost_basis_cents, net_book_value_cents, components: {source: cents}}.
    """
    method = _text(asset.get("book_method")) or "straight_line"
    rate = _count(asset.get("book_declining_rate_bps")) or DEFAULT_DECLINING_RATE_BPS
    components = _components(asset, improvements, life_key="book_life_months",
                             salvage_key="book_salvage_cents")
    stop = month_index(month_of(disposed_on)) if month_of(disposed_on) else None

    by_month: dict[int, dict[str, int]] = {}
    if method != "none":
        for component in components:
            amounts = component_amounts(component["cost"], component["salvage"],
                                        component["life"], method, rate)
            first = month_index(component["start"])
            for offset, amount in enumerate(amounts):
                index = first + offset
                if stop is not None and index >= stop:
                    break
                if amount:
                    bucket = by_month.setdefault(index, {})
                    bucket[component["source"]] = bucket.get(component["source"], 0) + amount

    rows, accumulated = [], 0
    for index in sorted(by_month):
        month = month_from_index(index)
        amount = sum(by_month[index].values())
        accumulated += amount
        basis = sum(c["cost"] for c in components if month_index(c["start"]) <= index)
        rows.append({
            "month": month,
            "period_end": month_end(month),
            "amount_cents": amount,
            "accumulated_cents": accumulated,
            "cost_basis_cents": basis,
            "net_book_value_cents": basis - accumulated,
            "components": dict(by_month[index]),
        })
    return {
        "method": method,
        "salvage_cents": _cents(asset.get("book_salvage_cents")),
        "cost_basis_cents": sum(c["cost"] for c in components),
        "components": [{k: c[k] for k in ("source", "label", "start", "cost", "salvage", "life")}
                       for c in components],
        "rows": rows,
    }


def scheduled_through(schedule: dict, month: str) -> int:
    """The schedule's accumulated depreciation through `month` inclusive."""
    total = 0
    for row in schedule["rows"]:
        if row["month"] > month:
            break
        total = row["accumulated_cents"]
    return total


TAX_NOTE = ("Tax depreciation is shown, never booked. A simple method computed from "
            "the tax columns, or the amounts entered from your accountant's figures. "
            "MACRS tables, Section 179, bonus depreciation and tax conventions are not "
            "modelled: ask your accountant. Not tax advice.")


def tax_schedule(asset: dict, improvements: Iterable[dict] = (),
                 entries: Iterable[dict] = (), disposed_on: str = "") -> dict:
    """Tax depreciation by calendar year -- for the accountant's eyes only.

    operator_entered: the asset_tax_entries rows, as typed. straight_line /
    declining: the same component arithmetic as the books, with the tax
    life, salvage and rate. none: nothing.
    """
    method = _text(asset.get("tax_method")) or "none"
    if method == "operator_entered":
        rows = sorted(({"year": _count(e.get("tax_year")),
                        "amount_cents": _cents(e.get("amount_cents")),
                        "basis_note": _text(e.get("basis_note"))} for e in entries),
                      key=lambda row: row["year"])
        return {"method": method, "rows": rows, "note": TAX_NOTE}
    if method not in ("straight_line", "declining"):
        return {"method": method, "rows": [], "note": TAX_NOTE}
    shadow = {**asset, "book_method": method,
              "book_life_months": asset.get("tax_life_months"),
              "book_salvage_cents": asset.get("tax_salvage_cents"),
              "book_declining_rate_bps": asset.get("tax_declining_rate_bps")}
    # An improvement's own life is a BOOK life; under tax it takes the
    # asset's remaining tax life (the accountant decides otherwise).
    tax_improvements = [{**w, "life_months": ""} for w in improvements]
    monthly = book_schedule(shadow, tax_improvements, disposed_on)
    by_year: dict[int, int] = {}
    for row in monthly["rows"]:
        year = int(row["month"][:4])
        by_year[year] = by_year.get(year, 0) + row["amount_cents"]
    return {"method": method,
            "rows": [{"year": year, "amount_cents": amount, "basis_note": "simple method"}
                     for year, amount in sorted(by_year.items())],
            "note": TAX_NOTE}


# === pure: disposal ==========================================================

def disposal_result(cost_basis_cents: int, accumulated_cents: int,
                    proceeds_cents: int = 0, insurance_cents: int = 0) -> dict:
    """Net book value and gain (positive) or loss (negative) on disposal.

    gain_loss = proceeds + insurance recovery - (cost basis - accumulated
    depreciation). Integer cents in, integer cents out.
    """
    nbv = int(cost_basis_cents) - int(accumulated_cents)
    gain_loss = int(proceeds_cents) + int(insurance_cents) - nbv
    return {"cost_basis_cents": int(cost_basis_cents),
            "accumulated_depreciation_cents": int(accumulated_cents),
            "net_book_value_cents": nbv,
            "proceeds_cents": int(proceeds_cents),
            "insurance_recovery_cents": int(insurance_cents),
            "gain_loss_cents": gain_loss}


def disposal_lines(result: dict, accounts: dict) -> list[dict]:
    """The disposal journal's lines. Balanced by construction:

        DR accumulated depreciation   A
        DR proceeds                   P      (when P > 0)
        DR insurance receivable       I      (when I > 0)
        DR loss on disposal           -G     (when a loss)
            CR asset cost                    C
            CR gain on disposal              G   (when a gain)

    A + P + I + loss = C + gain, because G = P + I - (C - A).
    `accounts` keys: cost, accumulated, proceeds, insurance, gain, loss.
    """
    lines = []

    def debit(key, amount, memo):
        if amount > 0:
            lines.append({"account_id": accounts[key], "debit_cents": amount,
                          "credit_cents": 0, "memo": memo})

    def credit(key, amount, memo):
        if amount > 0:
            lines.append({"account_id": accounts[key], "debit_cents": 0,
                          "credit_cents": amount, "memo": memo})

    gain_loss = result["gain_loss_cents"]
    debit("accumulated", result["accumulated_depreciation_cents"], "accumulated depreciation removed")
    debit("proceeds", result["proceeds_cents"], "proceeds")
    debit("insurance", result["insurance_recovery_cents"], "insurance recovery")
    debit("loss", -gain_loss if gain_loss < 0 else 0, "loss on disposal")
    credit("cost", result["cost_basis_cents"], "cost basis removed")
    credit("gain", gain_loss if gain_loss > 0 else 0, "gain on disposal")
    return lines


def accounts_needed_for_disposal(result: dict) -> list[str]:
    needed = ["cost"]
    if result["accumulated_depreciation_cents"] > 0:
        needed.append("accumulated")
    if result["proceeds_cents"] > 0:
        needed.append("proceeds")
    if result["insurance_recovery_cents"] > 0:
        needed.append("insurance")
    if result["gain_loss_cents"] > 0:
        needed.append("gain")
    if result["gain_loss_cents"] < 0:
        needed.append("loss")
    return needed


# === I/O: reading ============================================================

class BooksUnavailable(Exception):
    """Something the pass must read could not be read. Nothing is booked."""


def _rows(base, collection, *, optional=False):
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        if optional:
            return []
        raise BooksUnavailable(f"{collection} is not installed")
    except Exception as exc:
        raise BooksUnavailable(f"{collection} could not be read: {str(exc)[:120]}") from exc


def read_settings(base) -> dict[str, str]:
    """Every app_settings key with a value. Not installed is "nothing
    configured"; unreadable raises -- a per-kind account override that
    could not be read must not quietly fall back to the general one."""
    settings = {}
    for row in _rows(base, "app_settings", optional=True):
        key, value = _text(row.get("key")), _text(row.get("value"))
        if key and value and key not in settings:
            settings[key] = value
    return settings


def _asset_accounts(asset: dict, settings: dict) -> dict[str, str]:
    return {
        "cost": _text(asset.get("asset_account_id")) or settings.get("assets.journal.cost_account", ""),
        "accumulated": (_text(asset.get("accumulated_account_id"))
                        or settings.get("assets.journal.accumulated_account", "")),
        "expense": (_text(asset.get("expense_account_id"))
                    or settings.get("assets.journal.depreciation_account", "")),
        "funding": (_text(asset.get("funding_account_id"))
                    or settings.get("assets.journal.funding_account", "")),
    }


class Books:
    """One read of the books for a pass: journals by marker, lines by journal,
    and which journals were reversed (action_reverse_journal's marker)."""

    def __init__(self, base):
        self.base = base
        self.refresh()

    def refresh(self):
        journals = _rows(self.base, "fin_journals")
        lines = _rows(self.base, "fin_journal_lines")
        self.by_marker = {}
        self.reversed = set()
        for journal in journals:
            marker = _text(journal.get("generated_from"))
            if marker:
                self.by_marker[marker] = journal
            if marker.startswith("reversal:"):
                self.reversed.add(marker[len("reversal:"):])
        self.lines = {}
        for line in lines:
            self.lines.setdefault(_text(line.get("journal_id")), []).append(line)

    def has(self, marker: str) -> bool:
        return marker in self.by_marker

    def live_amount(self, marker: str) -> int:
        """The debit total of the journal under `marker`, 0 when there is none
        or it was reversed. A draft counts: it is waiting to be posted, and
        booking the same month again would post it twice."""
        journal = self.by_marker.get(marker)
        if not journal or _text(journal.get("id")) in self.reversed:
            return 0
        return sum(_cents(line.get("debit_cents")) for line in self.lines.get(_text(journal.get("id")), []))

    def booked_depreciation(self, asset_id: str) -> dict[str, int]:
        prefix = f"fixed_assets/{asset_id}/depreciation/"
        return {marker[len(prefix):]: self.live_amount(marker)
                for marker in self.by_marker if marker.startswith(prefix)}


def _compose(base, books, report, *, marker, date, description, lines, owner_id,
             entity_id, actor, kind="standard"):
    result = object_finance.compose_posted_journal(
        base, generated_from=marker, date=date, description=description,
        lines=lines, owner_id=owner_id, entity_id=entity_id, kind=kind, actor=actor)
    entry = {"marker": marker, **{k: v for k, v in result.items() if k != "ok"}}
    if not result.get("ok"):
        report["errors"].append(entry)
        return None
    if result.get("journal_id") and not result.get("skipped"):
        report["posted"].append(entry)
    elif result.get("skipped"):
        report["skipped"].append(entry)
    books.refresh()
    return result


def _fresh(collection, row, base):
    """The row as stored now (one record read), so a compare-and-set is made
    against what is on file rather than a collection-wide read from earlier
    in the pass -- whose rev differs as soon as any write to the collection
    adds a column, which is not a change anybody made to this row."""
    return object_records.get_collection_record(collection, row["id"], base_dir=base)


def _stamp(collection, row, changes, base, actor, *, decided_from=True):
    """A trusted stamp. With `decided_from` (the default) it is a
    compare-and-set against `row`, the row the decision was made from: if a
    person changed it since, nothing is written and the next pass decides
    again from what they wrote. A read-only stamp (a journal id) is no
    decision and is written plainly: nobody but the server can change one."""
    try:
        return object_records.update_collection_record(
            collection, row["id"], changes, base_dir=base, actor=actor,
            preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(row) if decided_from else None)
    except object_records.VersionConflictError:
        return None


def _new_report(**extra):
    return {"posted": [], "skipped": [], "waiting": [], "errors": [], **extra}


# === I/O: one asset ==========================================================

def books_pass_for_asset(base, asset_id: str, *, as_of: str = "",
                         actor: str = ACTOR) -> dict:
    """Bring the books up to date with one asset's register entries.

    In order, each step only when the one before it is on the books:
    capitalization, then improvements and repairs, then monthly
    depreciation through the last month that has ended on or before
    `as_of` (and before any disposal month), then the disposal. Every
    journal carries a generated_from marker, so running this again --
    tomorrow, twice at once, from a replayed event -- composes nothing
    that is already there.
    """
    as_of = _text(as_of)[:10] or _dt.date.today().isoformat()
    report = _new_report(asset_id=asset_id, as_of=as_of)
    try:
        settings = read_settings(base)
        asset = object_records.get_collection_record("fixed_assets", asset_id, base_dir=base)
        books = Books(base)
        work_rows = [w for w in _rows(base, "asset_work") if _text(w.get("asset_id")) == asset_id]
        disposals = [d for d in _rows(base, "asset_disposals") if _text(d.get("asset_id")) == asset_id]
    except object_records.RecordNotFoundError:
        report["errors"].append({"error": f"no asset {asset_id}"})
        return report
    except BooksUnavailable as exc:
        report["errors"].append({"error": str(exc)})
        return report

    status = _text(asset.get("status"))
    if status not in ("in_service", "disposed"):
        report["waiting"].append({"step": "in_service", "reason": "not placed in service yet"})
        return report
    owner, entity = _text(asset.get("owner_id")), _text(asset.get("entity_id"))
    accounts = _asset_accounts(asset, settings)
    name = _text(asset.get("name")) or asset_id

    # 1. capitalization ------------------------------------------------------
    if _text(asset.get("capitalization")) != "booked_elsewhere":
        marker = f"fixed_assets/{asset_id}/capitalization"
        if not books.has(marker):
            missing = [k for k in ("cost", "funding") if not accounts[k]]
            if missing:
                report["waiting"].append({"step": "capitalization", "reason": "accounts unconfigured",
                                          "needs": _needs(missing)})
                return report
            if _compose(base, books, report, marker=marker,
                        date=_text(asset.get("placed_in_service_on")),
                        description=f"Fixed asset placed in service: {name}",
                        lines=[{"account_id": accounts["cost"], "debit_cents": _cents(asset.get("cost_cents")),
                                "credit_cents": 0, "memo": f"cost of {name}"},
                               {"account_id": accounts["funding"], "debit_cents": 0,
                                "credit_cents": _cents(asset.get("cost_cents")), "memo": "paid for"}],
                        owner_id=owner, entity_id=entity, actor=actor) is None:
                return report
        if _text(books.by_marker.get(marker, {}).get("id")) and not _text(asset.get("capitalization_journal_id")):
            stamped = _stamp("fixed_assets", asset,
                             {"capitalization_journal_id": books.by_marker[marker]["id"]}, base, actor,
                             decided_from=False)
            asset = stamped or asset

    # 2. improvements and repairs --------------------------------------------
    blocked = False
    for work in sorted(work_rows, key=lambda w: (_text(w.get("performed_on")), _text(w.get("id")))):
        if not _post_work(base, books, report, asset, accounts, settings, work, actor):
            blocked = True
            break
    if blocked:
        return report
    work_rows = [w for w in _rows(base, "asset_work") if _text(w.get("asset_id")) == asset_id]
    improvements = [w for w in work_rows if _text(w.get("treatment")) == "improvement"
                    and _text(w.get("status")) == "posted"]

    # 3. depreciation -----------------------------------------------------------
    disposal = disposals[0] if disposals else None
    disposed_on = _text(disposal.get("disposed_on")) if disposal else ""
    schedule = book_schedule(asset, improvements, disposed_on)
    if schedule["rows"]:
        missing = [k for k in ("expense", "accumulated") if not accounts[k]]
        if missing:
            report["waiting"].append({"step": "depreciation", "reason": "accounts unconfigured",
                                      "needs": _needs(missing)})
            return report
    booked = books.booked_depreciation(asset_id)
    running = 0
    for row in schedule["rows"]:
        if row["period_end"] > as_of:
            break
        month = row["month"]
        running += booked.get(month, 0)
        marker = f"fixed_assets/{asset_id}/depreciation/{month}"
        if books.has(marker):
            continue
        amount = row["accumulated_cents"] - running
        if amount < 0:
            report["waiting"].append({"step": "depreciation", "month": month,
                                      "reason": (f"the books hold {-amount} cents more depreciation "
                                                 "than the schedule: ask your accountant")})
            continue
        if amount == 0:
            continue
        result = _compose(base, books, report, marker=marker, date=row["period_end"],
                          description=f"Depreciation {month}: {name}",
                          lines=[{"account_id": accounts["expense"], "debit_cents": amount,
                                  "credit_cents": 0, "memo": f"{name} {month}"},
                                 {"account_id": accounts["accumulated"], "debit_cents": 0,
                                  "credit_cents": amount, "memo": f"{name} {month}"}],
                          owner_id=owner, entity_id=entity, actor=actor, kind="adjusting")
        if result is None:
            return report
        running += amount

    # 4. disposal ---------------------------------------------------------------
    if disposal:
        _post_disposal(base, books, report, asset, accounts, settings, disposal,
                       schedule, as_of, actor)
    return report


def _needs(keys):
    names = {"cost": "assets.journal.cost_account (or the asset's asset_account_id)",
             "accumulated": "assets.journal.accumulated_account (or the asset's accumulated_account_id)",
             "expense": "assets.journal.depreciation_account (or the asset's expense_account_id)",
             "funding": "assets.journal.funding_account (or the asset's funding_account_id)",
             "proceeds": "assets.journal.proceeds_account (or the disposal's proceeds_account_id)",
             "insurance": "assets.journal.insurance_receivable_account (or the disposal's insurance_account_id)",
             "gain": "assets.journal.gain_account",
             "loss": "assets.journal.loss_account (or assets.journal.<kind>_loss_account)",
             "repair": "assets.journal.repair_account (or the work's expense_account_id)",
             "paid_from": "assets.journal.funding_account (or the work's paid_from_account_id)"}
    return [names.get(k, k) for k in keys]


def _post_work(base, books, report, asset, accounts, settings, work, actor) -> bool:
    """Book one improvement or repair. False when the pass must stop here
    (an earlier entry not on the books would make every later number wrong)."""
    marker = f"asset_work/{work['id']}"
    work = _fresh("asset_work", work, base)
    treatment = _text(work.get("treatment"))
    elsewhere = _text(work.get("booking")) == "booked_elsewhere"
    posted = _text(work.get("status")) == "posted"
    if posted and (elsewhere or books.has(marker)):
        if books.has(marker) and not _text(work.get("journal_id")):
            _stamp("asset_work", work, {"journal_id": books.by_marker[marker]["id"]}, base, actor,
                   decided_from=False)
        return True

    debit_key = "cost" if treatment == "improvement" else "repair"
    debit = (accounts["cost"] if treatment == "improvement"
             else _text(work.get("expense_account_id")) or settings.get("assets.journal.repair_account", ""))
    credit = _text(work.get("paid_from_account_id")) or settings.get("assets.journal.funding_account", "")
    if not elsewhere:
        missing = [k for k, v in ((debit_key, debit), ("paid_from", credit)) if not v]
        if missing:
            report["waiting"].append({"step": "asset_work", "work_id": work["id"],
                                      "reason": "accounts unconfigured", "needs": _needs(missing)})
            return False

    if not posted:
        stamped = _stamp("asset_work", work, {
            "status": "posted",
            "posted_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}, base, actor)
        if stamped is None:
            report["waiting"].append({"step": "asset_work", "work_id": work["id"],
                                      "reason": "changed while the pass read it; the next pass decides"})
            return False
        work = stamped
    if elsewhere:
        report["skipped"].append({"marker": marker, "skipped": "booked elsewhere (recorded only)"})
        return True

    amount = _cents(work.get("amount_cents"))
    what = "Improvement" if treatment == "improvement" else "Repair"
    name = _text(asset.get("name")) or _text(asset.get("id"))
    result = _compose(base, books, report, marker=marker, date=_text(work.get("performed_on")),
                      description=f"{what} to {name}: {_text(work.get('description'))}"[:300],
                      lines=[{"account_id": debit, "debit_cents": amount, "credit_cents": 0,
                              "memo": f"{what.lower()} ({_text(work.get('basis'))}): {_text(work.get('reason'))}"[:200]},
                             {"account_id": credit, "debit_cents": 0, "credit_cents": amount,
                              "memo": "paid for"}],
                      owner_id=_text(asset.get("owner_id")), entity_id=_text(asset.get("entity_id")),
                      actor=actor)
    if result is None:
        return False
    if result.get("journal_id"):
        _stamp("asset_work", work, {"journal_id": result["journal_id"]}, base, actor,
               decided_from=False)
    return True


def _approved_loss_event(base, loss_event_id):
    if not loss_event_id:
        return None
    try:
        event = object_records.get_collection_record("loss_events", loss_event_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
        return None
    return event if _text(event.get("status")) == "approved" else None


def _post_disposal(base, books, report, asset, accounts, settings, disposal, schedule,
                   as_of, actor):
    asset_id = _text(asset.get("id"))
    marker = f"asset_disposals/{disposal['id']}"
    disposal = _fresh("asset_disposals", disposal, base)
    disposed_on = _text(disposal.get("disposed_on"))
    kind = _text(disposal.get("kind"))
    if disposed_on > as_of:
        report["waiting"].append({"step": "disposal", "reason": f"dated {disposed_on}, after {as_of}"})
        return

    if _text(disposal.get("status")) != "posted":
        if kind in DISPOSALS_NEEDING_APPROVAL and not _approved_loss_event(
                base, _text(disposal.get("loss_event_id"))):
            report["waiting"].append({
                "step": "disposal", "reason": (f"a {kind} is booked once its loss event is approved: "
                                               "set loss_event_id to an approved loss event")})
            return
        # Every month before the disposal month must be on the books first,
        # or the net book value is a guess.
        before = month_from_index(month_index(month_of(disposed_on)) - 1)
        wanted = scheduled_through(schedule, before)
        held = sum(books.booked_depreciation(asset_id).values())
        if held != wanted:
            report["waiting"].append({"step": "disposal", "reason": (
                f"depreciation through {before} is not all on the books "
                f"({held} of {wanted} cents)")})
            return
        improvements = sum(_cents(w.get("amount_cents")) for w in _rows(base, "asset_work")
                           if _text(w.get("asset_id")) == asset_id
                           and _text(w.get("treatment")) == "improvement"
                           and _text(w.get("status")) == "posted")
        result = disposal_result(_cents(asset.get("cost_cents")) + improvements, held,
                                 _cents(disposal.get("proceeds_cents")),
                                 _cents(disposal.get("insurance_recovery_cents")))
        disposal_accounts = _disposal_accounts(accounts, settings, disposal, kind)
        missing = [k for k in accounts_needed_for_disposal(result) if not disposal_accounts[k]]
        if missing:
            report["waiting"].append({"step": "disposal", "reason": "accounts unconfigured",
                                      "needs": _needs(missing)})
            return
        stamped = _stamp("asset_disposals", disposal, {
            "status": "posted",
            "cost_basis_cents": str(result["cost_basis_cents"]),
            "accumulated_depreciation_cents": str(result["accumulated_depreciation_cents"]),
            "net_book_value_cents": str(result["net_book_value_cents"]),
            "gain_loss_cents": str(result["gain_loss_cents"]),
            "posted_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        }, base, actor)
        if stamped is None:
            report["waiting"].append({"step": "disposal",
                                      "reason": "changed while the pass read it; the next pass decides"})
            return
        disposal = stamped

    # Posted: the stamps are the numbers (doctrine #1); compose from them.
    result = disposal_result(_cents(disposal.get("cost_basis_cents")),
                             _cents(disposal.get("accumulated_depreciation_cents")),
                             _cents(disposal.get("proceeds_cents")),
                             _cents(disposal.get("insurance_recovery_cents")))
    if not books.has(marker):
        disposal_accounts = _disposal_accounts(accounts, settings, disposal, kind)
        missing = [k for k in accounts_needed_for_disposal(result) if not disposal_accounts[k]]
        if missing:
            report["waiting"].append({"step": "disposal", "reason": "accounts unconfigured",
                                      "needs": _needs(missing)})
            return
        name = _text(asset.get("name")) or asset_id
        composed = _compose(base, books, report, marker=marker, date=disposed_on,
                            description=f"Disposal ({kind}) of {name}",
                            lines=disposal_lines(result, disposal_accounts),
                            owner_id=_text(asset.get("owner_id")),
                            entity_id=_text(asset.get("entity_id")), actor=actor)
        if composed is None:
            return
    journal = books.by_marker.get(marker) or {}
    if journal.get("id") and not _text(disposal.get("journal_id")):
        _stamp("asset_disposals", disposal, {"journal_id": journal["id"]}, base, actor,
               decided_from=False)
    report["disposal"] = result
    if _text(asset.get("status")) != "disposed":
        try:
            object_records.update_collection_record(
                "fixed_assets", asset_id, {"status": "disposed", "disposed_on": disposed_on},
                base_dir=base, actor=actor, preserve_read_only=True)
        except Exception as exc:
            report["errors"].append({"step": "disposal", "error": f"asset not marked disposed: {str(exc)[:160]}"})


def _disposal_accounts(accounts, settings, disposal, kind):
    return {
        "cost": accounts["cost"],
        "accumulated": accounts["accumulated"],
        "proceeds": (_text(disposal.get("proceeds_account_id"))
                     or settings.get("assets.journal.proceeds_account", "")),
        "insurance": (_text(disposal.get("insurance_account_id"))
                      or settings.get("assets.journal.insurance_receivable_account", "")),
        "gain": settings.get("assets.journal.gain_account", ""),
        "loss": (settings.get(f"assets.journal.{kind}_loss_account", "")
                 or settings.get("assets.journal.loss_account", "")),
    }


# === I/O: one loss event =====================================================

def books_pass_for_loss(base, loss_event_id: str, *, actor: str = ACTOR) -> dict:
    """What an APPROVED loss event books itself, which is only what nothing
    else books:

    - a write-off, when no stock move, asset or hand journal carries the
      loss and the event names the account it came out of
      (write_off_account_id): DR the loss account / CR that account, for
      final_amount_cents, marker loss_events/{id};
    - an insurance recovery, once insurance_status is paid: DR insurance
      receivable / CR the recovery account, marker loss_events/{id}/recovery
      -- unless a posted disposal already carried a recovery for this event
      (then the disposal's journal holds it, and booking it here too would
      count the cheque twice).

    An inventory loss is booked by its stock move (system_stock_books or
    action_apply_count); an equipment loss by its disposal. The event is the
    evidence and the approval those numbers trace back to.
    """
    report = _new_report(loss_event_id=loss_event_id)
    try:
        settings = read_settings(base)
        event = object_records.get_collection_record("loss_events", loss_event_id, base_dir=base)
        books = Books(base)
        disposals = [d for d in _rows(base, "asset_disposals", optional=True)
                     if _text(d.get("loss_event_id")) == loss_event_id]
    except object_records.RecordNotFoundError:
        report["errors"].append({"error": f"no loss event {loss_event_id}"})
        return report
    except BooksUnavailable as exc:
        report["errors"].append({"error": str(exc)})
        return report
    if _text(event.get("status")) != "approved":
        report["waiting"].append({"step": "approval", "reason": "not approved"})
        return report
    owner, entity = _text(event.get("owner_id")), _text(event.get("entity_id"))
    kind = _text(event.get("kind"))
    loss_account = (_text(event.get("loss_account_id"))
                    or settings.get(f"losses.journal.{kind}_account", "")
                    or settings.get("losses.journal.loss_account", ""))

    # write-off
    carried_by = ("stock move" if _text(event.get("stock_move_id"))
                  else "asset disposal" if _text(event.get("asset_id"))
                  else "hand journal" if _text(event.get("journal_id")) else "")
    amount = _cents(event.get("final_amount_cents"))
    marker = f"loss_events/{loss_event_id}"
    if carried_by:
        report["skipped"].append({"marker": marker, "skipped": f"the loss is booked by its {carried_by}"})
    elif not _text(event.get("write_off_account_id")):
        report["skipped"].append({"marker": marker,
                                  "skipped": "no write_off_account_id: nothing names where the loss came from"})
    elif amount > 0:
        if not books.has(marker):
            if not loss_account:
                report["waiting"].append({"step": "write_off", "reason": "accounts unconfigured",
                                          "needs": ["losses.journal.loss_account (or the event's loss_account_id)"]})
                return report
            if _compose(base, books, report, marker=marker,
                        date=_text(event.get("discovered_on")) or _text(event.get("occurred_on")),
                        description=f"Loss ({kind}): {_text(event.get('what'))}"[:300],
                        lines=[{"account_id": loss_account, "debit_cents": amount, "credit_cents": 0,
                                "memo": f"loss event {loss_event_id}"},
                               {"account_id": _text(event.get("write_off_account_id")), "debit_cents": 0,
                                "credit_cents": amount, "memo": "written off"}],
                        owner_id=owner, entity_id=entity, actor=actor) is None:
                return report
        journal = books.by_marker.get(marker) or {}
        if journal.get("id") and not _text(event.get("writeoff_journal_id")):
            event = _stamp("loss_events", event, {"writeoff_journal_id": journal["id"]}, base, actor,
                           decided_from=False) or event

    # insurance recovery
    recovery = _cents(event.get("insurance_recovery_cents"))
    marker = f"loss_events/{loss_event_id}/recovery"
    if _text(event.get("insurance_status")) == "paid" and recovery > 0:
        on_disposal = [d for d in disposals if _text(d.get("status")) == "posted"
                       and _cents(d.get("insurance_recovery_cents")) > 0]
        if on_disposal:
            report["skipped"].append({"marker": marker, "skipped": "the recovery is on the disposal's journal"})
        elif not books.has(marker):
            receivable = settings.get("assets.journal.insurance_receivable_account", "")
            credit = settings.get("losses.journal.recovery_account", "")
            missing = [k for k, v in (("assets.journal.insurance_receivable_account", receivable),
                                      ("losses.journal.recovery_account", credit)) if not v]
            if missing:
                report["waiting"].append({"step": "recovery", "reason": "accounts unconfigured",
                                          "needs": missing})
                return report
            if _compose(base, books, report, marker=marker,
                        date=_text(event.get("recovered_on")) or _text(event.get("occurred_on")),
                        description=f"Insurance recovery ({kind}): {_text(event.get('what'))}"[:300],
                        lines=[{"account_id": receivable, "debit_cents": recovery, "credit_cents": 0,
                                "memo": _text(event.get("insurance_claim_ref")) or "insurance"},
                               {"account_id": credit, "debit_cents": 0, "credit_cents": recovery,
                                "memo": f"loss event {loss_event_id}"}],
                        owner_id=owner, entity_id=entity, actor=actor) is None:
                return report
        journal = books.by_marker.get(marker) or {}
        if journal.get("id") and not _text(event.get("recovery_journal_id")):
            _stamp("loss_events", event, {"recovery_journal_id": journal["id"]}, base, actor,
                   decided_from=False)
    return report


# === I/O: the whole register =================================================

def run_register(base, *, as_of: str = "", asset_ids: Iterable[str] | None = None,
                 loss_event_ids: Iterable[str] | None = None, actor: str = ACTOR) -> dict:
    """The pass over every asset (or the ones named) and every approved loss
    event (or the ones named). One asset's trouble never stops another's."""
    as_of = _text(as_of)[:10] or _dt.date.today().isoformat()
    summary = {"as_of": as_of, "assets": [], "loss_events": [], "errors": []}
    try:
        if asset_ids is None:
            asset_ids = [_text(a.get("id")) for a in _rows(base, "fixed_assets")
                         if _text(a.get("status")) in ("in_service", "disposed")]
        if loss_event_ids is None:
            loss_event_ids = [_text(e.get("id")) for e in _rows(base, "loss_events", optional=True)
                              if _text(e.get("status")) == "approved"]
    except BooksUnavailable as exc:
        summary["errors"].append(str(exc))
        return summary
    for asset_id in asset_ids:
        try:
            summary["assets"].append(books_pass_for_asset(base, asset_id, as_of=as_of, actor=actor))
        except Exception as exc:  # one asset never stops the next
            summary["errors"].append(f"{asset_id}: {str(exc)[:200]}")
    for event_id in loss_event_ids:
        try:
            summary["loss_events"].append(books_pass_for_loss(base, event_id, actor=actor))
        except Exception as exc:
            summary["errors"].append(f"{event_id}: {str(exc)[:200]}")
    summary["posted"] = sum(len(r["posted"]) for r in summary["assets"] + summary["loss_events"])
    return summary


def asset_overview(base, asset: dict) -> dict:
    """Everything an asset's schedule page shows, as data: the book schedule
    (improvements recorded but not yet booked included, so a person sees
    what the next pass will do) with what each month already has on the
    books beside it, the tax schedule, the work, the disposal."""
    asset_id = _text(asset.get("id"))

    def rows(collection):
        return [r for r in _rows(base, collection, optional=True)
                if _text(r.get("asset_id")) == asset_id]

    work = sorted(rows("asset_work"), key=lambda w: (_text(w.get("performed_on")), _text(w.get("id"))))
    disposals = rows("asset_disposals")
    disposal = disposals[0] if disposals else None
    disposed_on = _text(disposal.get("disposed_on")) if disposal else ""
    improvements = [w for w in work if _text(w.get("treatment")) == "improvement"]
    schedule = book_schedule(asset, improvements, disposed_on)
    booked = Books(base).booked_depreciation(asset_id)
    for row in schedule["rows"]:
        row["booked_cents"] = booked.get(row["month"], 0)
    return {
        "asset": asset,
        "book": schedule,
        "booked_total_cents": sum(booked.values()),
        "tax": tax_schedule(asset, improvements, rows("asset_tax_entries"), disposed_on),
        "work": work,
        "disposal": disposal,
    }
