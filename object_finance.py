"""Pure computed helpers over packages/app-finance's collections.

Mirrors the predecessor system's own design for its finance app (reconciled
against a private predecessor-system audit, not part of this repo): journal
totals and the trial balance were COMPUTED PROPERTIES, folded from journal
lines on read, never stored or enforced. This module keeps that exact
posture:

- journal_totals() folds fin_journal_lines for one journal into
  (total_debits_cents, total_credits_cents, is_balanced). Nothing writes
  these numbers back onto the journal record -- there is no totals-
  stamping HANDLES handler in this package, unlike app-invoices'
  invoice_totals or app-orders' order_totals. That absence is
  deliberate: the source's own posting flow never enforced or cached a
  balance either (posting is a bare draft->posted status flip -- see
  packages/app-finance/schemas/fin_journals.json's status field help and
  dbbasic-package.json's Deferred list). A future slice could add a
  HANDLES handler that stamps a balance-check warning, but that would be
  new behavior the source never had, so it stays out of this migration.

- trial_balance() is the one report this v1 slice ships (the predecessor
  system's own reports "filter posted lines", per the same reconciled
  source audit). Profit & loss, balance sheet, and cash flow are the same
  fold shape
  over the same posted-lines data and are DEFERRED -- not built here
  (see dbbasic-package.json's description).

Both functions are read-only folds over object_records.read_collection_
records(); base_dir is the caller's responsibility, same convention as
packages/app-invoices/objects/system/invoice_totals.py's own _data_dir()
helper (this module is a plain library, not a DBBASIC object, so it has
no request payload to read an identity or base_dir override from -- see
this module's own callers for how each resolves base_dir).

Integer-cents arithmetic only, per 00-doctrine-and-contract.md: money is
always a whole number of cents, parsed defensively (blank/None -> 0)
since a hand-edited TSV row or a partially-filled form draft can leave a
*_cents field blank.

compose_posted_journal() joined this module later, at the doctrine-#4
extraction threshold (docs/logic-decisions.md): once system_books
(payments/refunds/bounces/issues), fin_recurring_runner (adjusting
entries), and action_reverse_journal (mirrors) had each hand-rolled the
same create-journal -> create-lines -> verify -> post sequence, the third
composer (system_stock_books, inventory losses) triggered the extraction.
Callers own POLICY (which accounts, what amount, when to compose); this
function owns MECHANICS (idempotency by provenance, draft -> lines ->
re-read -> verify balance -> post). Composed entries are storage-level
writes that bypass the HTTP-only balance hook, so the re-verify here is
the gate for every generated journal; the hook remains the gate for
human entries.

profit_and_loss() and balance_sheet() close the gap this module's own
docstring flagged as deferred above and that plan/accounting-coverage-
and-usability.md's M1 calls the highest-value missing piece: the two
financial statements everything else in this codebase has been building
toward. Both are the same fold shape as trial_balance() -- posted-only,
owner-scoped the same non-negotiable way -- just re-bucketed by sign
convention per account type instead of by raw debit/credit columns.
Neither stores or caches anything; call them again and the numbers are
whatever the ledger says right now.
"""
from __future__ import annotations

import datetime as _dt
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Callable, Iterable

import object_collections
import object_ids
import object_records
from object_versions import DEFAULT_DATA_DIR

# Chart-of-accounts display order for trial_balance rows: the conventional
# accounting statement order (assets, liabilities, equity, then income,
# expense), matching fin_accounts.json's account_type enum order. Any
# account_type not in this map (should not happen -- the schema enum is
# closed) sorts last rather than raising.
_ACCOUNT_TYPE_ORDER = {
    "asset": 0,
    "liability": 1,
    "equity": 2,
    "income": 3,
    "expense": 4,
}

_STATUS_POSTED = "posted"


# A caller's require rules, applied to the rows a report folds
# (object_access.Access.fenced): (collection, rows) -> the rows the caller's
# fences let through. None: no caller (the daemon, an admin-level report).
Fence = Callable[[str, list], list]


def _read(collection: str, *, base_dir, roots, fence: Fence | None) -> list[dict[str, Any]]:
    rows = object_records.read_collection_records(collection, base_dir=base_dir, roots=roots)
    return rows if fence is None else fence(collection, rows)


def to_cents(value: Any) -> int:
    """Parse a stored numeric string as an integer number of cents.

    THE defensive ledger parser for this codebase. Public because three
    other modules had byte-identical private copies of it (app-invoices'
    invoice_totals._to_int, app-orders' order_totals._to_int, and an
    inlined bare int() in object_banking.reconciliation) -- one shared
    floor-parser is one place to be right about rounding.

    Deliberately NOT the same function as object_money.to_minor (which
    refuses inexact input) or object_money.quantize_minor (which rounds
    half-up on request) or object_banking.parse_cents (which also strips
    currency symbols and locale separators from bank exports). Those are
    three different policies for three different jobs, and merging them
    would silently change what a number means somewhere.

    Decimal (never a bare float) so a stray fractional value in a
    hand-edited row can't introduce binary-float rounding error before
    the floor -- same discipline invoice_totals.py's own _to_int uses.
    Blank/None -> 0.
    """
    text = str(value or "").strip()
    if not text:
        return 0
    return int(Decimal(text).to_integral_value(rounding=ROUND_FLOOR))


# Historical private name, kept so this module's own callers stay unchanged.
_to_cents = to_cents


def journal_totals(
    journal_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Fold fin_journal_lines for one journal into computed totals.

    Returns {"total_debits_cents", "total_credits_cents", "is_balanced"}.
    is_balanced is total_debits_cents == total_credits_cents -- true for
    a journal with zero lines (0 == 0), same as any other computed-
    property equality check. Nothing here checks whether journal_id
    actually refers to an existing fin_journals record: a dangling or
    unknown id simply folds zero matching lines and returns a balanced
    zero total, the same graceful-empty behavior a fresh draft journal
    (no lines yet) gets.
    """
    lines = object_records.read_collection_records("fin_journal_lines", base_dir=base_dir, roots=roots)

    total_debits_cents = 0
    total_credits_cents = 0
    for line in lines:
        if line.get("journal_id") != journal_id:
            continue
        total_debits_cents += _to_cents(line.get("debit_cents"))
        total_credits_cents += _to_cents(line.get("credit_cents"))

    return {
        "total_debits_cents": total_debits_cents,
        "total_credits_cents": total_credits_cents,
        "is_balanced": total_debits_cents == total_credits_cents,
    }


def trial_balance(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    owner: str | None = None,
    fence: Fence | None = None,
) -> list[dict[str, Any]]:
    """Per-account debit/credit totals over POSTED journals only.

    Matches the source's own report semantics (reconciled against a
    private predecessor-system audit, not part of this repo: reports
    filter posted lines) -- a draft journal's lines never contribute,
    with no separate "is this journal balanced" check
    at all (that would be enforcement; the source never added it here
    either, see this module's docstring).

    owner, when given, restricts the fold to journals owned by that
    user (fin_journals.owner_id == owner) before any line is summed.
    This is NOT a convenience filter -- callers that read a specific
    user's financial data (e.g. packages/app-finance/objects/site/
    trial_balance.py) MUST pass owner=<that user's id>, because this
    function reads collections directly via object_records and is not
    itself subject to the row_filter owner_id=$user_id permission rule
    that packages/app-finance/permissions/rules.json enforces on the
    HTTP /collections/* API. Passing owner=None folds every owner's
    posted journals together and is only appropriate for an operator/
    admin-level caller (nothing in this package calls it that way yet).

    Returns a list of {"account_id", "account_name", "account_code",
    "account_type", "debit_total_cents", "credit_total_cents"} rows, one
    per account that has at least one posted line -- accounts with zero
    posted activity are omitted rather than listed at zero, since this
    is a fold over lines, not an enumeration of the chart of accounts.
    Sorted in conventional statement order (asset, liability, equity,
    income, expense), then by account code/name within each type.
    """
    journals = _read("fin_journals", base_dir=base_dir, roots=roots, fence=fence)
    posted_journal_ids = {
        journal.get("id")
        for journal in journals
        if journal.get("status") == _STATUS_POSTED
        and (owner is None or journal.get("owner_id") == owner)
    }
    if not posted_journal_ids:
        return []

    lines = _read("fin_journal_lines", base_dir=base_dir, roots=roots, fence=fence)
    totals_by_account: dict[str, list[int]] = {}
    for line in lines:
        if line.get("journal_id") not in posted_journal_ids:
            continue
        account_id = line.get("account_id")
        if not account_id:
            continue
        bucket = totals_by_account.setdefault(account_id, [0, 0])
        bucket[0] += _to_cents(line.get("debit_cents"))
        bucket[1] += _to_cents(line.get("credit_cents"))

    if not totals_by_account:
        return []

    accounts_by_id = {
        account.get("id"): account
        for account in _read("fin_accounts", base_dir=base_dir, roots=roots, fence=fence)
    }

    rows = []
    for account_id, (debit_total_cents, credit_total_cents) in totals_by_account.items():
        account = accounts_by_id.get(account_id, {})
        rows.append({
            "account_id": account_id,
            "account_name": account.get("name", ""),
            "account_code": account.get("code", ""),
            "account_type": account.get("account_type", ""),
            "debit_total_cents": debit_total_cents,
            "credit_total_cents": credit_total_cents,
        })

    rows.sort(key=lambda row: (
        _ACCOUNT_TYPE_ORDER.get(row["account_type"], 99),
        row["account_code"],
        row["account_name"],
    ))
    return rows


_UNREADABLE = object()  # sentinel: could not scan fin_journals for a marker


def _scan_provenance(base_dir, generated_from):
    try:
        for row in object_records.read_collection_records("fin_journals", base_dir=base_dir):
            if row.get("generated_from") == generated_from:
                return row
    except Exception:
        return _UNREADABLE
    return None


def find_journal_by_provenance(base_dir, generated_from):
    """The fin_journals row stamped with this generated_from, else None.

    Unreadable books also return None -- callers that need the
    do-not-risk-a-duplicate posture get it inside compose_posted_journal,
    which distinguishes 'absent' from 'could not tell'.
    """
    row = _scan_provenance(base_dir, generated_from)
    return None if row is _UNREADABLE else row


UNREADABLE = _UNREADABLE


def accounts_missing(base_dir, account_ids):
    """Public name of _accounts_missing, for a caller that wants to say
    BEFORE writing anything whether its journal could be booked
    (app-counter's waste action). UNREADABLE when the chart cannot be read."""
    return _accounts_missing(base_dir, account_ids)


def _accounts_missing(base_dir, account_ids):
    """The account ids (in order, once each) the chart of accounts does not
    have; [] when all exist; _UNREADABLE when fin_accounts cannot be read.
    A blank id is missing."""
    try:
        chart = {str(row.get("id") or "") for row in
                 object_records.read_collection_records("fin_accounts", base_dir=base_dir)}
    except Exception:
        return _UNREADABLE
    out = []
    for account_id in account_ids:
        if (not account_id or account_id not in chart) and account_id not in out:
            out.append(account_id)
    return out


def compose_posted_journal(base_dir, *, generated_from, date, description,
                           lines, owner_id, entity_id="", kind="standard",
                           actor="object_finance", post=True, if_closed="next_open",
                           access=None):
    """Compose one journal from line specs and post it when balanced.

    lines: iterable of {"account_id", "debit_cents", "credit_cents",
    optional "memo", optional "entity_id" (defaults to the journal's)}.
    Returns {"ok": True, ...} shapes:
      already composed -> {"ok", "skipped", "journal_id", "posted"}
      nothing to book  -> {"ok", "skipped"}
      composed         -> {"ok", "journal_id", "posted", maybe "note",
                           maybe "redated"}
    and {"ok": False, "error"} for unusable line amounts, or (if_closed=
    "refuse") a date inside a closed period. post=False composes but
    always leaves the draft (recurring templates without auto_post).

    A date inside a closed period (fin_closed_periods) is never written.
    Every composer used to write it anyway: they write below the HTTP hook
    that holds the period lock, so a payment received on the 29th and
    recorded after the month was closed posted into the closed month, and
    nothing told anybody (bug report 2026-11-30-01-58-25-CST, composed
    journals post into closed periods). The lock itself is now the schema's locked check
    (hook_fin_journals.LOCKED_CHECK), so a write into a closed period is
    refused whoever makes it; this function decides what a composer does
    instead, before it gets that far:

      if_closed="next_open" (the default): book on the first day after the
        closed period(s) covering the natural date -- the ordinary practice
        for a late-arriving fact in settled books, and the only answer for
        a reaction nobody is watching (refusing would leave a payment that
        really arrived off the books for good). The journal says so three
        ways: occurred_on keeps the natural date, period_review is
        "pending" (counted on the attention board until somebody marks it
        reviewed), and the description names the closed period. The
        result carries "redated".
      if_closed="refuse": answer {"ok": False, "error", "closed_period"}
        and write nothing -- for a person at the keyboard who can pick the
        date (action_reverse_journal).

    The period read is strict: closed periods that cannot be read raise
    (as the locked check would at the write) rather than read as open.

    access: an object_access.Access when a person asked for this journal
    (action_reverse_journal). The header, every line and the posted header
    must then be inside that person's require rules, asked before anything
    is written ({"ok": False, "refused": True} otherwise), and each write
    checks its final row again (row_check). None for the unattended
    composers, which write for the box, not for a caller.
    """
    normalized, debits, credits = [], 0, 0
    for spec in lines or []:
        if not isinstance(spec, dict):
            continue
        try:
            dr = int(spec.get("debit_cents") or 0)
            cr = int(spec.get("credit_cents") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "line amounts must be integer cents"}
        if dr < 0 or cr < 0:
            return {"ok": False, "error": "line amounts must not be negative"}
        debits += dr
        credits += cr
        normalized.append({
            "account_id": str(spec.get("account_id") or ""),
            "debit_cents": str(dr),
            "credit_cents": str(cr),
            "memo": str(spec.get("memo") or ""),
            "entity_id": str(spec.get("entity_id") or entity_id or ""),
        })

    if generated_from:
        existing = _scan_provenance(base_dir, generated_from)
        if existing is _UNREADABLE:
            return {"ok": True, "skipped": "books unreadable; not risking a duplicate"}
        if existing is not None:
            return {"ok": True, "skipped": f"already composed: {generated_from}",
                    "journal_id": existing.get("id"),
                    "posted": existing.get("status") == "posted"}

    if not normalized or (debits == 0 and credits == 0):
        return {"ok": True, "skipped": "zero amount"}

    # Every account must exist in the chart BEFORE the header is written.
    # A line naming an account the chart does not have is refused by the
    # line's relation check -- after the header already landed -- so a box
    # with account settings but no chart of accounts got a silent EMPTY
    # draft journal for every waste move (Corner Cup, a Haiku simulation of
    # a counter cafe): nothing booked, and nothing said so. Now nothing is
    # written and the answer names the accounts the chart lacks.
    missing = _accounts_missing(base_dir, [spec["account_id"] for spec in normalized])
    if missing is _UNREADABLE:
        return {"ok": False, "error": ("The chart of accounts (fin_accounts) could not be "
                                       "read, so nothing was booked."),
                "books_unreadable": True}
    if missing:
        return {"ok": False, "missing_accounts": missing,
                "error": (f"The chart of accounts has no account "
                          f"{', '.join(repr(a) for a in missing)}, so nothing was booked. "
                          f"Set up the chart of accounts (fin_accounts) or point the "
                          f"setting at an account that exists.")}

    journal_id = object_ids.new_uuid4()
    natural = str(date or "")
    redated = None
    if access is not None:
        header = {"id": journal_id, "date": natural, "description": description or "",
                  "status": "draft", "generated_from": generated_from or "", "kind": kind,
                  "owner_id": owner_id or "", **({"entity_id": entity_id} if entity_id else {})}
        planned = [{"journal_id": journal_id, "owner_id": owner_id or "", **spec}
                   for spec in normalized]
        if not (access.within_requires("create", "fin_journals", header)
                and all(access.within_requires("create", "fin_journal_lines", line)
                        for line in planned)
                and (not post or access.within_requires(
                    "update", "fin_journals", {**header, "status": "posted"}))):
            return {"ok": False, "refused": True,
                    "error": ("A required condition refuses this journal or one of its lines "
                              "for you, so nothing was booked.")}
    checks = ({"journal": access.row_check("create", "fin_journals"),
               "line": access.row_check("create", "fin_journal_lines"),
               "post": access.row_check("update", "fin_journals")}
              if access is not None else {"journal": None, "line": None, "post": None})
    # Two looks at most: the second only when a period was closed between
    # the first look and the header write (the locked check refused it).
    for attempt in (1, 2):
        booked, passed = (next_open_date(natural, base_dir=base_dir,
                                         owner_id=owner_id or "", entity_id=entity_id or "")
                          if natural else ("", []))
        if passed and if_closed == "refuse":
            first = passed[0]
            return {"ok": False,
                    "error": (f"{natural[:10]} falls in a closed period ({first.get('start_date')} "
                              f"to {first.get('end_date')}); nothing was booked."),
                    "closed_period": {"id": first.get("id", ""),
                                      "start_date": first.get("start_date", ""),
                                      "end_date": first.get("end_date", "")}}
        journal = {
            "id": journal_id,
            "date": booked if passed else natural,
            "description": description or "",
            "status": "draft",
            "generated_from": generated_from or "",
            "kind": kind,
            "owner_id": owner_id or "",
        }
        redated = None
        if passed:
            redated = _redated(natural, booked, passed)
            journal["description"] = _redated_description(description or "", redated)
            journal["occurred_on"] = redated["occurred_on"]
            journal["period_review"] = "pending"
        if entity_id:
            journal["entity_id"] = entity_id
        try:
            object_records.create_collection_record(
                "fin_journals", journal, base_dir=base_dir, actor=actor,
                allow_computed_submission=False,
                # occurred_on is read_only: no client sets it, a composer does.
                preserve_read_only=bool(passed),
                row_check=checks["journal"],
            )
        except object_records.CheckRefusedError as exc:
            if (attempt == 2 or exc.check != PERIOD_CHECK
                    or exc.code != "check_refused"):
                raise
            continue
        except object_records.UniqueConstraintError as exc:
            break_with = _already_composed(base_dir, generated_from, exc)
            if break_with is None:
                raise
            return break_with
        break
    for spec in normalized:
        line = {
            "id": object_ids.new_uuid4(),
            "journal_id": journal_id,
            "account_id": spec["account_id"],
            "debit_cents": spec["debit_cents"],
            "credit_cents": spec["credit_cents"],
            "owner_id": owner_id or "",
        }
        if spec["memo"]:
            line["memo"] = spec["memo"]
        if spec["entity_id"]:
            line["entity_id"] = spec["entity_id"]
        object_records.create_collection_record(
            "fin_journal_lines", line, base_dir=base_dir, actor=actor,
            row_check=checks["line"],
        )

    # Balanced by construction; verify by RE-READING what actually landed
    # before posting (a failed line write must never post a lopsided entry).
    landed = journal_totals(journal_id, base_dir=base_dir)
    extra = {"redated": redated} if redated else {}
    if (post and landed["is_balanced"] and landed["total_debits_cents"] > 0):
        object_records.update_collection_record(
            "fin_journals", journal_id, {"status": "posted"},
            base_dir=base_dir, actor=actor, row_check=checks["post"],
        )
        return {"ok": True, "journal_id": journal_id, "posted": True, **extra}
    note = ("left draft: did not balance" if not landed["is_balanced"]
            else "left draft: post not requested")
    return {"ok": True, "journal_id": journal_id, "posted": False, "note": note, **extra}


def _already_composed(base_dir, generated_from, exc):
    """The answer for a header refused by the unique generated_from, or
    None for any other unique key (which stays an error)."""
    # fin_journals declares generated_from unique, checked inside the
    # write lock. The provenance scan above runs before it, so two
    # callers that overlapped (two clicks on Reverse, a handler and a
    # replay of the same event) both found nothing and both composed:
    # four mirrors of one journal posted. The header is written before
    # any line, so the one that loses here has written nothing; it is
    # answered exactly as a later call would be.
    if "generated_from" not in exc.fields:
        return None
    holder = {}
    try:
        holder = object_records.get_collection_record(
            "fin_journals", exc.existing_id, base_dir=base_dir)
    except Exception:
        pass
    return {"ok": True, "skipped": f"already composed: {generated_from}",
            "journal_id": exc.existing_id,
            "posted": holder.get("status") == "posted"}


# The name of hook_fin_journals' locked check (fin_journals.json
# `locked_checks`), so a refusal from it is told apart from any other.
PERIOD_CHECK = "closed_period"

# description's schema max_length; a redated note must fit inside it.
_DESCRIPTION_MAX = 300


def next_open_date(date_text, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                   owner_id: str = "", entity_id: str = "") -> tuple[str, list[dict]]:
    """(the first date on or after date_text no closed period covers, the
    closed periods passed over to reach it -- empty when date_text is open).

    "The next open period" is the day after the covering period ends, and
    again after that if the next stretch is closed too (November closed,
    then December: a late November payment lands on January 1). Each step
    moves strictly forward, so it ends. Always strict: an unreadable
    fin_closed_periods raises, because an answer of "open" from books it
    cannot see is exactly the write the lock exists to stop.
    """
    current = str(date_text or "").strip()[:10]
    passed: list[dict] = []
    while current:
        period = closed_period_for(current, base_dir=base_dir, owner_id=owner_id,
                                   entity_id=entity_id, strict=True)
        if period is None:
            break
        passed.append(period)
        end = _dt.date.fromisoformat(str(period.get("end_date") or "")[:10])
        current = (end + _dt.timedelta(days=1)).isoformat()
    return current, passed


def _redated(natural, booked, passed):
    return {
        "occurred_on": str(natural)[:10],
        "date": booked,
        "closed_periods": [{"id": p.get("id", ""), "start_date": p.get("start_date", ""),
                            "end_date": p.get("end_date", ""), "reason": p.get("reason", "")}
                           for p in passed],
        "message": (f"{str(natural)[:10]} falls in the closed period "
                    f"{passed[0].get('start_date')} to {passed[-1].get('end_date')}; "
                    f"booked on {booked}, the first open day, and flagged for review."),
    }


def _redated_description(description, redated):
    suffix = (f" [{redated['occurred_on']} fell in closed period "
              f"{redated['closed_periods'][0]['start_date']} to "
              f"{redated['closed_periods'][-1]['end_date']}]")
    return description[:max(0, _DESCRIPTION_MAX - len(suffix))] + suffix


def _date_in_range(date_value: Any, start: str, end: str) -> bool:
    """True when a journal's date string falls within the closed range
    [start, end], where either bound blank means "unbounded on that side"
    -- the same convention the page-level query params (?start=&end=&
    as_of=) use: an unset param means "don't filter this side", not some
    sentinel date.

    Dates are stored as plain ISO 8601 strings (fin_journals.date, schema
    type "date"), and ISO 8601 dates sort correctly as plain strings, so
    this is a string comparison, never a date-parsing exercise -- the
    same "don't reach for machinery you don't need" posture the rest of
    this module takes with money (Decimal only where floor-rounding
    actually matters, plain int/str everywhere else). A journal with a
    blank date (should not happen -- the schema marks it required, but a
    hand-edited TSV row or a partially-written draft can still produce
    one) sorts before every real date string and is therefore excluded by
    any non-blank start, which is the conservative choice for a report:
    an ambiguous-dated entry should not silently count as "in period"
    just because blank comes first alphabetically.
    """
    date_text = str(date_value or "")
    if start and date_text < start:
        return False
    if end and date_text > end:
        return False
    return True


def _posted_journal_ids(
    journals: list[dict[str, Any]], *, owner: str | None, entity_id: str, start: str, end: str,
) -> set[str]:
    """Shared posted+owner+entity+date filter for profit_and_loss/balance_sheet.

    Factored out of trial_balance's inline version (which has no date or
    entity filter -- it folds every posted journal an owner has ever
    made) because both statements below need the identical four-way
    filter and a subtle bug in one copy silently disagreeing with the
    other would be far worse here than in trial_balance's simpler case:
    the balance sheet's whole reason to exist is to say, loudly, when the
    ledger disagrees with itself.
    """
    return {
        journal.get("id")
        for journal in journals
        if journal.get("status") == _STATUS_POSTED
        and (owner is None or journal.get("owner_id") == owner)
        and (not entity_id or journal.get("entity_id") == entity_id)
        and _date_in_range(journal.get("date"), start, end)
    }


def _fold_account_totals(
    posted_journal_ids: set[str], *, base_dir, roots, fence: Fence | None = None,
) -> dict[str, list[int]]:
    """Fold fin_journal_lines into {account_id: [debit_cents, credit_cents]}
    for exactly the given set of already-filtered posted journal ids.
    Lines with no account_id are skipped (same defensive posture as
    trial_balance -- a hand-edited or partially-written row should not
    crash a report). Returns an empty dict, not an error, when the id set
    or the resulting totals are empty -- an empty ledger is a normal
    input to a report, not a failure.
    """
    totals_by_account: dict[str, list[int]] = {}
    if not posted_journal_ids:
        return totals_by_account
    lines = _read("fin_journal_lines", base_dir=base_dir, roots=roots, fence=fence)
    for line in lines:
        if line.get("journal_id") not in posted_journal_ids:
            continue
        account_id = line.get("account_id")
        if not account_id:
            continue
        bucket = totals_by_account.setdefault(account_id, [0, 0])
        bucket[0] += _to_cents(line.get("debit_cents"))
        bucket[1] += _to_cents(line.get("credit_cents"))
    return totals_by_account


def profit_and_loss(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    owner: str | None = None,
    roots: Iterable[Path] | None = None,
    start: str = "",
    end: str = "",
    entity_id: str = "",
    fence: Fence | None = None,
) -> dict[str, Any]:
    """Income statement: income and expense accounts, folded over POSTED
    journals dated within [start, end] (either bound blank = unbounded).

    Sign convention -- the one thing a P&L must get exactly right, since
    getting it backwards silently reports a profit as a loss and vice
    versa: income accounts are CREDIT-normal (a sale credits revenue), so
    each income row's amount_cents is (credit_total - debit_total) for
    that account. Expense accounts are DEBIT-normal (a purchase debits
    the expense), so each expense row's amount_cents is (debit_total -
    credit_total). Both are reported as the account's activity in its
    OWN natural direction -- a normal, healthy account of either type
    therefore shows a positive amount_cents; a negative amount_cents is
    not a bug, it is the report correctly saying that account ran
    contra to its own type (e.g. a revenue account with more debits than
    credits, from refunds booked straight to it rather than to a contra-
    revenue account -- this package has no contra-account convention, so
    that is exactly what a heavy refund period looks like here).

    owner, when given, restricts the fold to journals owned by that user
    -- the same non-negotiable contract trial_balance() documents: this
    function reads collections directly via object_records and is NOT
    subject to permissions/rules.json's row_filter the way the HTTP
    /collections/* API is, so any caller serving one user's data MUST
    pass owner=<that user's id>. entity_id, when given, additionally
    restricts to journals tagged with that entity (65 multi-entity);
    blank means "don't filter by entity" -- the same posture as a plain
    text field with no relation enforcement elsewhere in this schema.

    Returns {"period": {"start", "end"}, "income": [rows], "expenses":
    [rows], "total_income_cents", "total_expenses_cents",
    "net_income_cents"} where each row is {"account_id", "account_name",
    "account_code", "amount_cents"}. net_income_cents is
    total_income_cents - total_expenses_cents (a negative value is a net
    loss for the period, reported as-is, never clamped to zero). Accounts
    with zero net posted activity in the period are omitted, matching
    trial_balance's "fold over lines, not an enumeration of the chart of
    accounts" posture. Rows are sorted by account code then name. An
    empty or nonexistent ledger returns all-zero totals and empty row
    lists rather than raising.
    """
    journals = _read("fin_journals", base_dir=base_dir, roots=roots, fence=fence)
    posted_journal_ids = _posted_journal_ids(
        journals, owner=owner, entity_id=entity_id, start=start, end=end)

    period = {"start": start, "end": end}
    empty = {
        "period": period,
        "income": [],
        "expenses": [],
        "total_income_cents": 0,
        "total_expenses_cents": 0,
        "net_income_cents": 0,
    }
    if not posted_journal_ids:
        return empty

    totals_by_account = _fold_account_totals(posted_journal_ids, base_dir=base_dir, roots=roots, fence=fence)
    if not totals_by_account:
        return empty

    accounts_by_id = {
        account.get("id"): account
        for account in _read("fin_accounts", base_dir=base_dir, roots=roots, fence=fence)
    }

    income_rows: list[dict[str, Any]] = []
    expense_rows: list[dict[str, Any]] = []
    total_income_cents = 0
    total_expenses_cents = 0
    for account_id, (debit_total_cents, credit_total_cents) in totals_by_account.items():
        account = accounts_by_id.get(account_id, {})
        account_type = account.get("account_type", "")
        row = {
            "account_id": account_id,
            "account_name": account.get("name", ""),
            "account_code": account.get("code", ""),
        }
        if account_type == "income":
            amount_cents = credit_total_cents - debit_total_cents
            income_rows.append({**row, "amount_cents": amount_cents})
            total_income_cents += amount_cents
        elif account_type == "expense":
            amount_cents = debit_total_cents - credit_total_cents
            expense_rows.append({**row, "amount_cents": amount_cents})
            total_expenses_cents += amount_cents
        # asset/liability/equity accounts don't belong on a P&L at all --
        # skipped here, not an error; they surface on balance_sheet().

    def _sort_key(entry: dict[str, Any]) -> tuple[str, str]:
        return (entry["account_code"], entry["account_name"])

    income_rows.sort(key=_sort_key)
    expense_rows.sort(key=_sort_key)

    return {
        "period": period,
        "income": income_rows,
        "expenses": expense_rows,
        "total_income_cents": total_income_cents,
        "total_expenses_cents": total_expenses_cents,
        "net_income_cents": total_income_cents - total_expenses_cents,
    }


def balance_sheet(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    owner: str | None = None,
    roots: Iterable[Path] | None = None,
    as_of: str = "",
    entity_id: str = "",
    fence: Fence | None = None,
) -> dict[str, Any]:
    """Balance sheet: assets, liabilities, and equity as of a date (blank
    as_of = every posted journal, no upper bound).

    Sign convention: asset accounts are DEBIT-normal, so each asset row's
    amount_cents is (debit_total - credit_total). Liability and equity
    accounts are CREDIT-normal, so each of their rows is (credit_total -
    debit_total). Same "own natural direction" reporting posture as
    profit_and_loss() -- a negative amount_cents means that account ran
    contra to its own type, which is reported plainly rather than hidden.

    CRITICAL, and the reason this docstring is long: the fundamental
    accounting equation (assets == liabilities + equity) only holds once
    the CURRENT period's net income is folded into equity. A stored
    equity account only accumulates what has actually been posted TO it
    (owner contributions, prior retained earnings, draws) -- nothing in
    this package's posting flow ever sweeps a period's income and
    expense accounts into an equity account, because that sweep is a
    year-end CLOSE, and fin_journals.kind's "closing" enum value is
    reserved for exactly that close and is deliberately not built yet
    (see this module's and dbbasic-package.json's Deferred notes). Until
    a real close exists, this function computes net income itself (via
    profit_and_loss() over every posted journal up to as_of, no lower
    bound -- life-to-date earnings, not just one period) and adds it as
    ONE SYNTHETIC LINE in the equity section, labelled "Current period
    earnings" with an empty account_id/account_code. This line is
    DERIVED, not a stored fin_accounts row -- it does not appear in the
    chart of accounts, has no journal lines of its own, and would
    disappear (correctly) the moment a real close journal swept income
    and expense into retained earnings and this function were pointed at
    books that had already been closed. Treat it as a plug that keeps
    the equation honest pre-close, not as a feature to build further
    reports on top of.

    owner and entity_id have the same contract as profit_and_loss(): pass
    owner=<user id> to scope to that user's books (this function is NOT
    subject to permissions/rules.json's row_filter, same non-negotiable
    posture as trial_balance() and profit_and_loss()); entity_id, when
    given, additionally restricts to one set of books.

    Returns {"as_of", "assets": [rows], "liabilities": [rows], "equity":
    [rows] (stored equity accounts, then the synthetic earnings line
    last), "total_assets_cents", "total_liabilities_cents",
    "total_equity_cents" (includes the synthetic line),
    "balances": bool, "difference_cents"}. "balances" is exactly
    total_assets_cents == total_liabilities_cents + total_equity_cents.
    difference_cents is total_assets_cents - (total_liabilities_cents +
    total_equity_cents), signed and exact -- NEVER rounded, abs()'d, or
    silently swallowed. THIS IS THE SINGLE MOST VALUABLE THING THIS
    FUNCTION DOES: a balance sheet that does not balance means the ledger
    itself is broken (a line written with only one side, a partial write
    that lost its balancing leg, a bypass of compose_posted_journal's
    re-verify-before-post gate) and callers MUST surface "balances" and
    "difference_cents" prominently rather than rendering the statement as
    if everything is fine -- silence here is the failure mode this
    function exists to prevent.
    """
    journals = _read("fin_journals", base_dir=base_dir, roots=roots, fence=fence)
    posted_journal_ids = _posted_journal_ids(
        journals, owner=owner, entity_id=entity_id, start="", end=as_of)

    totals_by_account = _fold_account_totals(posted_journal_ids, base_dir=base_dir, roots=roots, fence=fence)

    accounts_by_id = {
        account.get("id"): account
        for account in _read("fin_accounts", base_dir=base_dir, roots=roots, fence=fence)
    }

    assets: list[dict[str, Any]] = []
    liabilities: list[dict[str, Any]] = []
    equity: list[dict[str, Any]] = []
    total_assets_cents = 0
    total_liabilities_cents = 0
    total_equity_cents = 0
    for account_id, (debit_total_cents, credit_total_cents) in totals_by_account.items():
        account = accounts_by_id.get(account_id, {})
        account_type = account.get("account_type", "")
        row = {
            "account_id": account_id,
            "account_name": account.get("name", ""),
            "account_code": account.get("code", ""),
        }
        if account_type == "asset":
            amount_cents = debit_total_cents - credit_total_cents
            assets.append({**row, "amount_cents": amount_cents})
            total_assets_cents += amount_cents
        elif account_type == "liability":
            amount_cents = credit_total_cents - debit_total_cents
            liabilities.append({**row, "amount_cents": amount_cents})
            total_liabilities_cents += amount_cents
        elif account_type == "equity":
            amount_cents = credit_total_cents - debit_total_cents
            equity.append({**row, "amount_cents": amount_cents})
            total_equity_cents += amount_cents
        # income/expense accounts don't get their own balance-sheet row --
        # their life-to-date net folds into the synthetic earnings line
        # below instead, per this function's docstring.

    def _sort_key(entry: dict[str, Any]) -> tuple[str, str]:
        return (entry["account_code"], entry["account_name"])

    assets.sort(key=_sort_key)
    liabilities.sort(key=_sort_key)
    equity.sort(key=_sort_key)

    pl = profit_and_loss(base_dir=base_dir, owner=owner, roots=roots, start="", end=as_of, entity_id=entity_id,
                         fence=fence)
    net_income_cents = pl["net_income_cents"]
    equity.append({
        "account_id": "",
        "account_name": "Current period earnings",
        "account_code": "",
        "amount_cents": net_income_cents,
    })
    total_equity_cents += net_income_cents

    difference_cents = total_assets_cents - (total_liabilities_cents + total_equity_cents)

    return {
        "as_of": as_of,
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
        "total_assets_cents": total_assets_cents,
        "total_liabilities_cents": total_liabilities_cents,
        "total_equity_cents": total_equity_cents,
        "balances": difference_cents == 0,
        "difference_cents": difference_cents,
    }

CLOSED_PERIODS_COLLECTION = "fin_closed_periods"


def closed_period_for(date_text, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                      owner_id: str = "", entity_id: str = "",
                      strict: bool = False) -> dict | None:
    """The closed period covering a date, if any -- the period-lock check.

    A closed period is the line under settled books: from start_date
    through end_date INCLUSIVE, nothing may be written, edited, or posted
    (the predecessor system modeled exactly this control -- reconciled
    against a private source audit, not part of this repo -- and it was
    the one it had that this system lacked). Scoping mirrors how
    books are scoped everywhere else: a period closes ONE owner's books,
    and an entity-specific period closes only that entity's journals while
    an entity-blank period closes the owner's unscoped journals.

    Plain string comparison on ISO dates, same as every date filter in
    this module. A journal with no date cannot be inside a closed period
    -- validation owns whether dates are required, not this check.

    `strict`: raise when fin_closed_periods cannot be read. Without it an
    unreadable collection answers None -- "not closed" -- and the period
    lock, the one gate on settled books, opens exactly when it cannot see.
    Under strict a collection that is not installed is still None: books
    that have never had a period closed have no closed periods, and that
    is a fact rather than an unknown. Every caller that gates on this
    asks strictly today (hook_fin_journals, hook_fin_journal_lines,
    action_reverse_journal); a new caller that GATES on the answer must
    pass strict=True as well. Same note as object_banking's gate reads.
    """
    date = str(date_text or "").strip()[:10]
    if not date:
        return None
    try:
        rows = object_records.read_collection_records(
            CLOSED_PERIODS_COLLECTION, base_dir=base_dir)
    except object_collections.CollectionNotFoundError:
        return None
    except Exception:
        if strict:
            raise
        return None
    for row in rows:
        if owner_id and row.get("owner_id") and row["owner_id"] != owner_id:
            continue
        row_entity = str(row.get("entity_id") or "")
        if row_entity != str(entity_id or ""):
            continue
        start = str(row.get("start_date") or "")[:10]
        end = str(row.get("end_date") or "")[:10]
        if start and end and start <= date <= end:
            return row
    return None
