"""Pre-write hook for fin_journals: balance before posting, closed periods
stay closed, and provenance markers are the machine's.

Two cross-record gates here, both therefore hook territory
(plan/pre-write-hook-spec.md), a third rule that is NOT here, and a
fourth gate on who may write the provenance marker:

1. **A journal must balance before it posts.** The aggregate block on the
   journal detail SHOWS debits vs credits, but nothing else stops an
   unbalanced draft -> posted move -- the predecessor's own documented
   weak spot.

2. **A closed period is closed.** Once a stretch of the books is settled
   (fin_closed_periods), no journal may be created dated inside it, no
   journal dated inside it may be edited, and none may be moved in or out
   by changing its date. Without this, last year's "final" numbers stay
   quietly editable forever -- the filed statements and the live books
   drift apart with nobody deciding they should. Reopening is a deliberate
   act (delete the period row, attributed in the change log), never a
   side effect of an edit.

   That used to say "edited" and mean it literally: the delete path ran
   no hook, so a journal dated in a closed year could not be re-described
   but could be removed. A delete is now refused the same way.

3. **Posted is final** -- but not here. A posted journal cannot be edited
   or deleted by anybody; that is the schema's `locked_when` rule on
   `status: posted`, checked by object_records inside the write lock for
   every writer, the composers included. It replaced nothing in this
   hook: this hook never froze a posted journal at all, so its owner
   could re-date one into another month's figures or delete it and leave
   its lines pointing at nothing.

4. **A provenance marker is the machine's.** `generated_from` is how every
   composer knows it has already booked a fact (object_finance.
   compose_posted_journal scans for it, and the schema declares it
   unique), so a journal carrying `payments/<id>` IS that payment's
   journal as far as the books are concerned. It is not read_only --
   object_materialize and the composers write it through ordinary
   storage-level calls -- and nothing stopped a person setting it: anybody
   who could create a journal could plant `payments/<id>` (or
   `fin_journals/<id>/reversal`, or a count's marker) on a draft of their
   own, and that payment, reversal or variance was then never booked,
   whoever owned it, because the composer answered "already composed".
   Blanking the marker on a machine-made draft was the opposite hole: the
   next pass composes the same fact again. Somebody who is not an admin
   now may not set, change or clear it; a journal they type keeps it
   blank. The composers write below this hook and are unaffected, and an
   existing journal keeps editing normally as long as the marker is sent
   back as it is.

Rejection-only; never transforms. Ordinary edits to a draft journal in an
open period pass untouched.

Gate 2 is also LOCKED_CHECK below, and that is the one that holds. This
hook runs only for HTTP writes, before the write lock; every composer
(payments, expenses, stock, wallets, bank lines, counts, recurring
entries) writes at the storage level, so until 2026-11-30 a period gate
here was a gate for human hands only: an expense incurred on the 15th and
approved after the month was closed posted into the closed month, and so
did a payment received on the 29th and recorded late (bug report
2026-11-30-01-58-25-CST). The docstring used to call that "a case that
should surface"; it surfaced as a filed month that changed. fin_journals.
json now declares the rule as `locked_checks.closed_period`, which
object_records calls inside the write lock for every writer -- composers,
materialize, imports, MCP, seeds -- holding the `fin_periods` lock that
every write to fin_journal_lines and fin_closed_periods also takes, so a
period closed while a journal is being written is decided against, not
raced. The hook keeps its copy for the early answer (and so an HTTP write
is refused with this module's message rather than the locked check's
identical one). What a composer does INSTEAD of writing into a closed
period is object_finance.compose_posted_journal's decision: the first
open day after it, flagged period_review=pending.

The period read is strict: if fin_closed_periods cannot be read the
answer is a 503, not "nothing is closed". The lock on settled books must
not open exactly when it cannot see.
"""

import os

import object_finance
import object_records
import object_schemas


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _period_error(period, date):
    reason = str(period.get("reason") or "").strip()
    label = f" ({reason})" if reason else ""
    return {
        "error": (f"The books from {period.get('start_date')} to {period.get('end_date')} "
                  f"are closed{label}; {date} falls inside. Corrections to a settled "
                  "period are new journals dated in the current period -- or, "
                  "deliberately, reopen the period by removing its fin_closed_periods "
                  "row (that act is attributed in the change log)."),
        "status": 409,
    }


_PERIODS_UNREADABLE = {
    "error": ("The closed periods could not be read, so nothing can say whether this "
              "journal falls inside settled books. Nothing was changed."),
    "status": 503,
}


def _is_admin(request):
    roles = (request.get("subject") or {}).get("roles") or []
    return "admin" in roles


def _marker(row):
    return str((row or {}).get("generated_from") or "").strip()


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update", "delete"):
        return None
    record = request.get("record") or {}
    existing = request.get("existing") or {}
    changes = request.get("changes") or {}
    base = _base_dir()

    # --- gate 4: the provenance marker -------------------------------------
    # Compared as values, not by presence in `changes`: a form or client
    # that sends the whole row back unchanged edits nothing.
    if action in ("create", "update") and not _is_admin(request):
        before = _marker(existing) if action == "update" else ""
        after = _marker(record)
        if after != before:
            return {
                "error": ("generated_from is the provenance marker a composer stamps on "
                          "the journal it books for a payment, a count, a reversal or a "
                          "schedule; it is not set or changed by hand. A journal you "
                          "type leaves it blank."),
                "status": 409,
            }

    # --- gate 2: closed periods ------------------------------------------
    owner = record.get("owner_id") or existing.get("owner_id") or ""
    entity = record.get("entity_id") or existing.get("entity_id") or ""

    if action == "create":
        dates = (record.get("date"),)
    elif action == "update":
        # Editing anything about a journal dated in a closed period is
        # rewriting settled books; moving a date INTO one is backdating.
        dates = (existing.get("date"), changes.get("date"))
    else:
        # Removing a journal dated in a closed period rewrites them more
        # thoroughly than any edit.
        dates = (existing.get("date"),)
    for date in dates:
        if not date:
            continue
        try:
            period = object_finance.closed_period_for(
                date, base_dir=base, owner_id=owner, entity_id=entity, strict=True)
        except Exception:
            return dict(_PERIODS_UNREADABLE)
        if period is not None:
            return _period_error(period, date)

    # --- gate 1: balance before posting -----------------------------------
    if action != "update":
        return None
    if changes.get("status") != "posted" or existing.get("status") == "posted":
        return None

    journal_id = record.get("id") or existing.get("id")
    lines = [
        line
        for line in object_records.read_collection_records("fin_journal_lines", base_dir=base)
        if line.get("journal_id") == journal_id
    ]
    if not lines:
        return {"error": "Cannot post an empty journal - add lines first.", "status": 409}

    debits = sum(object_finance.to_cents(line.get("debit_cents")) for line in lines)
    credits = sum(object_finance.to_cents(line.get("credit_cents")) for line in lines)
    if debits != credits:
        return {
            "error": (
                "Journal must balance before posting: "
                f"debits {debits} != credits {credits} (cents)."
            ),
            "status": 409,
        }
    return None


def _derived_fields(base):
    """Fields no writer edits: computed rollups (debit/credit totals,
    refreshed whenever a line moves) and read_only stamps. A change to
    only these is the platform keeping a derived value current, not
    somebody rewriting settled books -- the same exemption locked_when
    makes. An unreadable schema exempts nothing (fail closed)."""
    try:
        schema = object_schemas.get_schema("fin_journals", base_dir=base)
    except Exception:
        return frozenset()
    return frozenset(
        field["name"] for field in schema.get("fields") or []
        if field.get("type") == "computed" or field.get("read_only"))


def LOCKED_CHECK(request):
    """Gate 2, decided by object_records inside the write lock for every
    writer (fin_journals.json `locked_checks.closed_period`; see the module
    docstring). Reads only, and never asks who is writing: a closed period
    binds the owner, an admin and a composer alike.

    Each side of the write is judged by its OWN owner, entity and date --
    the row on file (update, delete) and the row as it would be stored
    (create, update) -- so moving a journal out of a closed period by
    re-dating it, or by re-pointing its entity, is refused like moving one
    in."""
    action = request.get("action")
    record = request.get("record") or {}
    existing = request.get("existing") or {}
    base = request.get("base_dir") or _base_dir()

    sides = []
    if action in ("update", "delete"):
        sides.append(existing)
    if action in ("create", "update"):
        sides.append(record)
    if action == "update":
        derived = _derived_fields(base)
        names = (set(existing) | set(record)) - derived - {"id"}
        if all(str(existing.get(n) or "") == str(record.get(n) or "") for n in names):
            return None

    for row in sides:
        date = row.get("date")
        if not date:
            continue
        try:
            period = object_finance.closed_period_for(
                date, base_dir=base, owner_id=row.get("owner_id") or "",
                entity_id=row.get("entity_id") or "", strict=True)
        except Exception:
            return dict(_PERIODS_UNREADABLE)
        if period is not None:
            return _period_error(period, date)
    return None
