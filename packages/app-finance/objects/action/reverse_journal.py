"""Reverse a posted journal: compose and post its mirror entry.

Posted journals are immutable by design (transitions: posted -> []); every
correction is a new compensating record (docs/logic-decisions.md #3). This
action is the one-click version of that doctrine -- and the first real
instance of a schema-derived action (the record's real verb, not an edit).

POST payload: {"journal_id": "...", "date"?: "YYYY-MM-DD"}. Allowed for
the journal's owner or an admin (the executing identity arrives in
request["_identity"]). Refuses non-posted journals and journals already
reversed (the unique generated_from key). The mirror swaps every line's debit/credit,
stamps kind=reversing + generated_from="reversal:{id}", and posts (a mirror
of a balanced entry is balanced by construction; re-verified anyway).

The period lock (docs/logic-decisions.md #7: a generated entry faces the
same gates). The mirror is dated `date` when given, else the original's
date, and is refused (409) when that date lies in a closed period of the
journal's books -- or when the closed periods cannot be read, because an
unreadable lock is not an open one. compose_posted_journal writes at the
storage level, so hook_fin_journals never sees this entry; the check has to
be here. Until 2026-11-28 it was not, and reversing a journal from a filed
quarter posted a mirror INTO the filed quarter
(bug-reports/2026-11-28-06-14-37-CST-reverse-journal-posts-into-closed-period).

What was rejected: silently dating the mirror "today" when the original's
period is closed. That is the usual answer in accounting, but it moves an
entry between periods without anybody choosing to, and "today" may itself
be closed or belong to a different set of books' calendar. Refusing names
the closed period and asks for a date; the person correcting filed books
picks the open period the correction belongs to.

The unattended composers (payments, expenses, stock, ...) do take the
"usual answer" -- the first open day, flagged for review -- because nobody
is there to ask (object_finance.compose_posted_journal). This action is a
person at the keyboard, so it asks: compose is called with
if_closed="refuse".

A period closed between this check and the write used to land the mirror
in it. It no longer can: fin_journals' locked check (hook_fin_journals.
LOCKED_CHECK) refuses the header inside the write lock, and compose, told
to refuse, answers that as a refusal rather than moving the date.
"""

import os
import re

import object_access
import object_finance
import object_records

ACTOR = "action_reverse_journal"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def POST(request):
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id") or ""
    roles = identity.get("roles") or []
    journal_id = str(request.get("journal_id") or "").strip()
    if not journal_id:
        return {"status": 400, "error": "journal_id is required"}

    base = _base_dir()
    try:
        # access: the journal must be the caller's own, or the caller an admin: checked on the next lines
        journal = object_records.get_collection_record("fin_journals", journal_id, base_dir=base)
    except Exception:
        return {"status": 404, "error": f"Journal not found: {journal_id}"}
    # A keeper's role or owning the journal is stricter than the allow rules,
    # not than a require: a journal outside one reads as missing.
    access = object_access.Access(identity, base_dir=base)
    if not access.within_requires("read", "fin_journals", journal):
        return {"status": 404, "error": f"Journal not found: {journal_id}"}

    # The books are kept by the bookkeeper and the owner (decision 5,
    # 2026-11-30): either may reverse any posted journal, as may an admin.
    keeper = {str(r).split(":", 1)[-1] for r in roles} & {"admin", "finance", "owner"}
    # Owning the journal narrows the permission engine, never replaces it:
    # the journal's owner reverses it only where the engine lets them
    # update it. app-finance switches the owner fallback off for
    # fin_journals (read, update, delete), so that is a rule's grant.
    owns = bool(user_id) and journal.get("owner_id") == user_id and access.can(
        "update", "fin_journals", journal)
    if not keeper and not owns:
        return {"status": 403, "error": ("Only the bookkeeper, the owner or an admin "
                                          "may reverse a journal.")}
    if journal.get("status") != "posted":
        return {"status": 409, "error": "Only a posted journal can be reversed; edit the draft instead."}

    # "Already reversed" is the books' provenance key, not a scan here:
    # fin_journals.generated_from is unique (inside the write lock), and
    # compose_posted_journal below answers a repeat with `skipped`.
    marker = f"reversal:{journal_id}"

    date = str(request.get("date") or "").strip() or str(journal.get("date") or "")
    if request.get("date") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"status": 400, "error": "date must be YYYY-MM-DD"}
    try:
        period = object_finance.closed_period_for(
            date, base_dir=base, owner_id=journal.get("owner_id", ""),
            entity_id=journal.get("entity_id", ""), strict=True)
    except Exception as exc:
        return {"status": 409,
                "error": ("Could not read the closed periods, so the reversal "
                          f"was not posted: {str(exc)[:200]}")}
    if period is not None:
        return {"status": 409,
                "error": (f"{date} falls in a closed period "
                          f"({period.get('start_date')} to {period.get('end_date')}"
                          f"{': ' + period['reason'] if period.get('reason') else ''}). "
                          "Pass a date in an open period for the reversal."),
                "closed_period": {"start_date": period.get("start_date", ""),
                                  "end_date": period.get("end_date", "")}}

    # access: lines of the journal checked above
    lines = [
        l for l in object_records.read_collection_records("fin_journal_lines", base_dir=base)
        if l.get("journal_id") == journal_id
    ]
    if not lines:
        return {"status": 409, "error": "Journal has no lines to reverse."}
    # A mirror of only the lines the caller may read would not balance and
    # would not reverse the journal: a fenced line refuses the reversal.
    if len(access.fenced("fin_journal_lines", lines)) != len(lines):
        return {"status": 403, "error": ("A required condition refuses a line of this journal "
                                         "for you, so it cannot be reversed.")}

    composed = object_finance.compose_posted_journal(
        base,
        generated_from=marker,
        date=date,
        description=f"Reversal of {journal.get('reference') or journal.get('description') or journal_id}",
        lines=[
            {
                "account_id": line.get("account_id", ""),
                "debit_cents": line.get("credit_cents", "0"),   # swapped
                "credit_cents": line.get("debit_cents", "0"),   # swapped
                "memo": line.get("memo", ""),
                "entity_id": line.get("entity_id", ""),
            }
            for line in lines
        ],
        owner_id=journal.get("owner_id", ""),
        entity_id=journal.get("entity_id", ""),
        kind="reversing",
        actor=ACTOR,
        if_closed="refuse",
        access=access,
    )
    if composed.get("refused"):
        return {"status": 403, "error": composed["error"]}
    if not composed.get("ok"):
        return {"status": 409, "error": composed.get("error", "could not compose the mirror"),
                **({"closed_period": composed["closed_period"]}
                   if composed.get("closed_period") else {})}
    if composed.get("skipped"):
        return {"status": 409, "error": f"Already reversed ({composed.get('journal_id', 'unknown')})."}
    if composed.get("posted"):
        return {"status": 200, "reversal_id": composed["journal_id"], "posted": True}
    return {"status": 200, "reversal_id": composed["journal_id"], "posted": False,
            "note": "left draft: mirror did not balance"}
