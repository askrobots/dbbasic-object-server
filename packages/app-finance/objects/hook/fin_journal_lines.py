"""Pre-write hook for fin_journal_lines: a settled journal's lines are
settled too.

A journal's AMOUNTS live in its lines. Whatever protects the journal
record -- the closed-period gate in hook_fin_journals, the schema's
`locked_when` on posted -- protects nothing if the lines under it can
still move. So the same two rules, checked from the line's side:

- **The parent journal is posted**: its lines are final. Balance is
  checked once, on draft -> posted; after that a line edited to 1 cent,
  a 777 debit added, or the credit line deleted each left a "posted"
  journal that did not balance, and nothing refused any of them.
- **The parent journal is dated in a closed period**: its lines are
  settled books.

Both are asked about EVERY journal the write touches. This hook used to
read only the journal_id the line would have after the write, so a line
was moved out of a posted FY2025 journal by PUTting journal_id to a 2026
draft: the hook looked up the new parent, found it open, and passed --
leaving the filed year at debit 0 / credit 10000. A move is a removal
from one journal and an addition to another, so both are checked. And it
did not run on delete at all.

    create  -> the journal the line joins
    update  -> the journal it is in AND the journal it would be in
    delete  -> the journal it is in

Rejection-only. Lines on draft journals in open periods pass untouched --
including the ordinary compose flow of drafting a journal and adding its
lines. A journal_id that does not resolve is left to relation validation
on create/update; on delete it means the line is an orphan, and removing
an orphan settles nothing.

Machine composers (object_finance.compose_posted_journal) write lines at
the storage level and then post; they do not reach this hook.

The closed-period half is also LOCKED_CHECK below
(fin_journal_lines.json `locked_checks.closed_period`), which
object_records calls inside the write lock for every writer, composers
included, holding the `fin_periods` lock that writes to fin_journals and
fin_closed_periods take too -- so neither the parent's date nor the
period can move under it. Until 2026-11-30 the period rule lived only
here, and the composers that write below this hook posted into closed
months (bug report 2026-11-30-01-58-25-CST).

The posted half stays advisory against a concurrent writer: a line edit
that overlaps the post is checked against the draft
(docs/validation-and-logic.md). It is not in the locked check because
the composers write a draft's lines and then post, and nothing else at
the storage level was found writing a posted journal's lines; a rule
about another collection's state belongs in a locked check the day one
is.

Reads fail closed: a journal or the closed periods that cannot be read is
a 503, not "not posted, not closed".
"""

import os

import object_collections
import object_finance
import object_records

_MISSING = (object_records.RecordNotFoundError,
            object_collections.CollectionNotFoundError,
            object_records.InvalidRecordIdError)


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _unreadable(what):
    return {"error": (f"{what} could not be read, so nothing can say whether this line "
                      "belongs to settled books. Nothing was changed."),
            "status": 503}


def _settled(journal_id, base, *, periods_only=False):
    """A refusal when this journal's lines may no longer change.
    periods_only: the closed-period rule alone (LOCKED_CHECK)."""
    try:
        journal = object_records.get_collection_record("fin_journals", journal_id, base_dir=base)
    except _MISSING:
        return None  # relation validation owns a missing journal
    except Exception:
        return _unreadable("The journal")

    try:
        period = object_finance.closed_period_for(
            journal.get("date"), base_dir=base,
            owner_id=journal.get("owner_id") or "",
            entity_id=journal.get("entity_id") or "",
            strict=True)
    except Exception:
        return _unreadable("The closed periods")
    if period is not None:
        reason = str(period.get("reason") or "").strip()
        label = f" ({reason})" if reason else ""
        return {
            "error": (f"This line belongs to a journal dated {journal.get('date')}, inside "
                      f"the closed period {period.get('start_date')} to "
                      f"{period.get('end_date')}{label}. Settled amounts are corrected by a "
                      "new journal in the current period, never by editing the old one's "
                      "lines."),
            "status": 409,
        }

    if not periods_only and str(journal.get("status") or "") == "posted":
        return {
            "error": (f"Journal {journal_id} is posted, and a posted journal's lines are "
                      "final: it balanced when it was posted and must go on balancing. "
                      "Correct it with a reversing journal, never by adding, editing, "
                      "moving or removing a line."),
            "status": 409,
        }
    return None


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update", "delete"):
        return None
    return _judge(request, _base_dir(), periods_only=False)


def _judge(request, base, *, periods_only):
    action = request.get("action")
    record = request.get("record") or {}
    existing = request.get("existing") or {}

    journals = []
    if action in ("update", "delete"):
        journals.append(str(existing.get("journal_id") or "").strip())
    if action in ("create", "update"):
        journals.append(str(record.get("journal_id") or "").strip())

    seen = set()
    for journal_id in journals:
        if not journal_id or journal_id in seen:
            continue  # required/relation validation owns a blank parent
        seen.add(journal_id)
        refusal = _settled(journal_id, base, periods_only=periods_only)
        if refusal:
            return refusal
    return None


def LOCKED_CHECK(request):
    """The closed-period rule, decided by object_records inside the write
    lock for every writer (see the module docstring). Same three cases as
    the hook -- the journal a line joins, the one it is in, both on a move
    -- read under the fin_periods lock. A parent that does not exist yet
    is allowed: object_materialize writes a generated journal's lines
    before its header (the header is its commit signal), and the header's
    own locked check refuses it if it is dated in a closed period."""
    if request.get("action") not in ("create", "update", "delete"):
        return None
    return _judge(request, request.get("base_dir") or _base_dir(), periods_only=True)
