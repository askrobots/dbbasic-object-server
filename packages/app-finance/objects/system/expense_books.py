"""system_expense_books -- HANDLES expenses writes; posts the journal.

An approved expense composes one balanced entry:

    DR  the expense account        (what it was for)
    CR  the clearing account       (company card or cash), OR
    CR  the reimbursable liability (when a person paid personally)

That second credit is the whole reason paid_by exists as a field. An
employee's own card creates a DEBT the business owes them; booking it
against the company's cash account claims money left an account it never
left, and the person is left chasing a reimbursement the ledger has no
record of. Most expense tools model this as a flag on a report; here it
is the account the credit lands in, which is the only place it can
actually be true.

Placement follows docs/logic-decisions.md #6: this is a REACTION
(post-commit, best-effort, never blocks the write), so it lives in an
event handler rather than the hook. Somebody recording that they bought a
plane ticket must not be stopped because nobody has mapped a chart of
accounts yet -- an unconfigured books mapping skips with a reason and the
expense stands.

Configuration (app_settings):
  expenses.journal.expense_account       default DR when an expense names none
  expenses.journal.paid_account          CR for company-paid spend
  expenses.journal.reimbursable_account  CR for personally-paid spend

The books follow the expense's state, by compensating entries only
(doctrine #3). An approved (or billed) expense must have exactly one live
booking matching its amount and accounts; any other status must have none.
"Live" means posted and not reversed -- a reversal is a journal stamped
generated_from "reversal:{journal_id}", the same marker
action_reverse_journal uses, so a hand reversal and this handler never
reverse one entry twice. So:

  approved -> rejected        the booking is reversed (it used to stay on
                              the books: rejected spend nobody approved)
  rejected -> ... -> approved after a correction, the booking matches
                              nothing live, so a new one is composed for
                              the corrected amount (the old "expenses/{id}"
                              marker used to block it, so the books kept
                              the first amount)
  an edit while approved      reverse the stale booking, book the new one

Idempotency by provenance (doctrine #7): the first booking is
"expenses/{id}" (as before), the n-th "expenses/{id}:{n}"; n is the count
of bookings that already exist, so a replayed event finds its own journal
and composes nothing, and a state that already matches the books is a
no-op.
"""

import os

import object_finance
import object_records

HANDLES = [
    "expenses.record.created",
    "expenses.record.updated",
]

ACTOR = "system_expense_books"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and str(row.get("value") or "").strip():
                return row["value"].strip()
    except Exception:
        pass
    return default


def _int(value):
    try:
        return int(str(value or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _text(value):
    return str(value if value is not None else "").strip()


def _record_for(request, base):
    record = request.get("record")
    if isinstance(record, dict) and record.get("id"):
        return record
    record_id = _text(request.get("record_id") or request.get("id"))
    if not record_id:
        return None
    try:
        return object_records.get_collection_record("expenses", record_id, base_dir=base)
    except Exception:
        return None


def _category_account(base, category_id):
    """The account the expense's category debits, "" when it names none,
    None when the category cannot be read.

    Between the expense's own account and the house default (0.19.0): a
    category is where "meals go to Meals & Entertainment" is said once. An
    unreadable category is not "no account": guessing the house default
    would post to a line the operator may have moved it off, so EVENT skips
    with a reason, as it does when the books themselves are unreadable."""
    if not category_id:
        return ""
    try:
        row = object_records.get_collection_record("expense_categories", category_id, base_dir=base)
    except object_records.RecordNotFoundError:
        return ""
    except Exception:
        return None
    return _text(row.get("account_id"))


_ON_THE_BOOKS = ("approved", "billed")


def _bookings(base, expense_id):
    """(bookings, reversed_ids, lines_by_journal) for one expense, or None
    when the books cannot be read -- never act on a guess about money."""
    marker = f"expenses/{expense_id}"
    try:
        journals = object_records.read_collection_records("fin_journals", base_dir=base)
        lines = object_records.read_collection_records("fin_journal_lines", base_dir=base)
    except Exception:
        return None
    bookings = [j for j in journals
                if j.get("generated_from") == marker
                or str(j.get("generated_from") or "").startswith(marker + ":")]
    reversed_ids = {str(j.get("generated_from"))[len("reversal:"):] for j in journals
                    if str(j.get("generated_from") or "").startswith("reversal:")}
    by_journal = {}
    for line in lines:
        by_journal.setdefault(line.get("journal_id"), []).append(line)
    return bookings, reversed_ids, by_journal


def _shape(lines):
    return sorted((_text(l.get("account_id")), _int(l.get("debit_cents")),
                   _int(l.get("credit_cents"))) for l in lines)


def _reverse(base, journal, lines):
    return object_finance.compose_posted_journal(
        base,
        generated_from=f"reversal:{journal['id']}",
        date=_text(journal.get("date")),
        description=f"Reversal of {_text(journal.get('description')) or journal['id']}",
        lines=[{"account_id": l.get("account_id", ""),
                "debit_cents": l.get("credit_cents", "0"),     # swapped
                "credit_cents": l.get("debit_cents", "0"),     # swapped
                "memo": l.get("memo", ""), "entity_id": l.get("entity_id", "")}
               for l in lines],
        owner_id=_text(journal.get("owner_id")),
        entity_id=_text(journal.get("entity_id")),
        kind="reversing",
        actor=ACTOR,
    )


def EVENT(request):
    base = _base_dir()
    expense = _record_for(request, base)
    if not expense:
        return {"ok": True, "skipped": "no expense in the event"}

    # What the books SHOULD hold for this expense: nothing until somebody
    # approved it (a draft expense is a note to self), and nothing again
    # once it is rejected.
    wanted = None
    amount = _int(expense.get("amount_cents"))
    if _text(expense.get("status")) in _ON_THE_BOOKS and amount > 0:
        debit = _text(expense.get("account_id"))
        if not debit:
            debit = _category_account(base, _text(expense.get("category_id")))
            if debit is None:
                return {"ok": True, "skipped": "expense category unreadable; not guessing the account"}
        debit = debit or _setting(base, "expenses.journal.expense_account")
        personal = _text(expense.get("paid_by")) == "personal"
        credit = _setting(
            base,
            "expenses.journal.reimbursable_account" if personal
            else "expenses.journal.paid_account")
        if not debit or not credit:
            return {"ok": True, "skipped": "accounts unconfigured",
                    "needs": ["expenses.journal.expense_account",
                              "expenses.journal.reimbursable_account" if personal
                              else "expenses.journal.paid_account"]}
        memo = ("reimbursable to " + _text(expense.get("owner_id")) if personal
                else "paid by the company")
        wanted = [
            {"account_id": debit, "debit_cents": amount, "credit_cents": 0,
             "memo": _text(expense.get("description"))},
            {"account_id": credit, "debit_cents": 0, "credit_cents": amount,
             "memo": memo},
        ]

    books = _bookings(base, expense["id"])
    if books is None:
        return {"ok": True, "skipped": "books unreadable; not risking a duplicate"}
    bookings, reversed_ids, by_journal = books
    live = [j for j in bookings
            if j.get("status") == "posted" and j.get("id") not in reversed_ids]

    reversals = []
    keep = None
    for journal in live:
        lines = by_journal.get(journal.get("id"), [])
        if wanted is not None and keep is None and _shape(lines) == _shape(wanted):
            keep = journal          # already on the books exactly as wanted
            continue
        reversed_entry = _reverse(base, journal, lines)
        if not reversed_entry.get("ok"):
            return reversed_entry
        reversals.append(reversed_entry.get("journal_id", ""))

    if wanted is None or keep is not None:
        if reversals:
            return {"ok": True, "reversed": reversals}
        if wanted is None:
            return {"ok": True, "skipped": "not approved"
                    if _text(expense.get("status")) not in _ON_THE_BOOKS else "zero amount"}
        return {"ok": True, "skipped": f"already composed: {keep.get('generated_from')}",
                "journal_id": keep.get("id"), "posted": True}

    marker = f"expenses/{expense['id']}"
    if bookings:
        marker = f"{marker}:{len(bookings) + 1}"
    composed = object_finance.compose_posted_journal(
        base,
        generated_from=marker,
        date=_text(expense.get("incurred_on")),
        description=f"Expense: {_text(expense.get('description')) or expense['id']}",
        lines=wanted,
        owner_id=_text(expense.get("owner_id")),
        entity_id=_text(expense.get("entity_id")),
        actor=ACTOR,
    )
    if reversals:
        composed = {**composed, "reversed": reversals}
    return composed


# EVENT is the verb the change dispatcher calls handlers with (see
# object_change_dispatch); the same POST-instead-of-EVENT slip as
# system_shop_fulfillment, fixed the same day. POST stays as an alias so
# an operator can poke the handler by hand over HTTP.
POST = EVENT
