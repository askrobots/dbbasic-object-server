"""action_generate_tm_invoice -- approved hours and costs become one invoice.

POST {project_id?, customer_name?, through_date?, grouping?, dry_run?}

The last mile of time-and-materials billing -- both halves of it, since
the materials are half the name. Deliberately the same shape as the
period biller: collect what is owed, raise ONE invoice, mark the sources
so a re-run raises nothing. Everything downstream is the machinery that
already ships -- totals rollup, portal link, send, aging, dunning,
payment, books.

Time and expenses land on the SAME invoice rather than two, because a
client engaged one firm for one project and should receive one bill for
it. Expenses bill at their stamped billable amount (cost plus whatever
markup was approved), and the line says so when there is a markup: a
pass-through cost quietly grossed up is the thing clients discover later
and remember.

Idempotency lives on the entries rather than in a dedup table. An entry
that already carries an invoice_id is never billed again, which means a
generator that crashed halfway through can simply be run again: the
entries it already stamped are skipped, the rest are picked up. Double
billing a client for the same hours is the failure a consultancy does not
get to explain twice.

Claims, not just stamps (2026-11-28). The stamp alone is checked only by
a run that starts after another finished. Two runs that overlapped both
read the same approved hours as unbilled and billed them on two invoices
(bug-reports/2026-11-28-06-14-52-CST-tm-invoice-concurrent-double-billing),
and two runs for one project and cut-off date produced two invoices with
the same number (bug-reports/2026-11-28-06-14-51-CST-tm-invoice-duplicate-
numbers). So a run now:

1. writes the invoice header first, as a draft with a zero total. The
   header carries `number_key`, which invoices.json declares unique, so
   the header write IS the number claim: a taken number (another run's, or
   one already on any invoice) moves on to the next suffix, -2, -3, ...
2. claims each entry and expense with a compare-and-set
   (expected_rev = the row it read): status billed + this invoice's id.
   An entry another run claimed first fails the compare and is left to
   that run's invoice.
3. writes lines for exactly what it claimed, then the totals. A run that
   claimed nothing deletes its empty header (which frees the number).

A run that dies between 2 and 3 leaves a DRAFT invoice whose notes say it
is incomplete, with the claimed entries pointing at it -- visible, never
sent on its own, and never billed twice. The old order (invoice, lines,
then stamps) could instead die after a line and before its stamp, and the
re-run billed that line again.

Whose invoice (app-invoices 0.25.0, the owner's decision B3a of
2026-12-06). The invoice and its lines are OWNED BY THE CUSTOMER they
bill -- the active user the contact customer_id names is linked to by
its staff-set linked_user_id (app-invoices 0.26.0; never matched by email) --
so the customer reads them through the same own-row rules as a checkout or subscription invoice, and the manager who
raised it is stamped in raised_by (read only). See _ownership. Invoices
raised before 0.25.0 are not rewritten: they keep the owner they were
raised with and read raised_by empty (docs/permissions-model.md,
"Who owns a machine-raised invoice").

What it will not do: rate anything. Rates were stamped at approval, back
when a human looked at the hours; re-deriving them here would let a rate
card edited last week silently reprice work approved last month. This
object only adds up numbers other people already agreed to.
"""

import os
from datetime import date, timedelta

import object_access
import object_collections
import object_identity
import object_ids
import object_rates
import object_records

ACTOR = "action_generate_tm_invoice"

GROUPINGS = ("detail", "by_person", "by_task")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default, access):
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and str(row.get("value") or "").strip():
                return row["value"].strip()
    except Exception:
        pass
    return default


def _int(value, default=0):
    try:
        return int(str(value or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _truthy(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _text(value):
    return str(value if value is not None else "").strip()


def _billable_entries(base, project_id, through, access):
    """Approved, unbilled hours for this project up to a date.

    An entry with an invoice_id is skipped no matter what its status says:
    the stamp is the fact, and trusting status alone would re-bill an
    entry somebody had hand-edited.
    """
    try:
        # access: role-only object (execute grant role:manager)
        rows = object_records.read_collection_records("time_logs", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return None
    except Exception as exc:
        raise Unreadable(f"time_logs: {str(exc)[:160]}") from exc
    out = []
    for row in _billable_by(access, "time_logs", access.fenced("time_logs", rows)):
        if _text(row.get("status")) != "approved":
            continue
        if _text(row.get("invoice_id")):
            continue
        if project_id and _text(row.get("project_id")) != project_id:
            continue
        worked = _text(row.get("started_at"))[:10]
        if through and worked and worked > through:
            continue
        if _int(row.get("amount_cents")) <= 0:
            continue
        out.append(row)
    return out


def _billable_by(access, collection, rows):
    """Of ``rows`` (already fenced for read), the ones a role-only run may
    bill for this caller: a manager's role is stricter than the allow
    rules, not than a require. A row is billed by marking it billed, so it
    must also be inside the caller's require rules for update as it is and
    as it will be (status billed, on an invoice). A row outside is not this
    caller's to bill and is left for someone it is not fenced from."""
    out = []
    for row in rows:
        billed = {**row, "status": "billed", "invoice_id": "pending"}
        if (access.within_requires("update", collection, row)
                and access.within_requires("update", collection, billed)):
            out.append(row)
    return out


class Unreadable(Exception):
    """What is billable could not be read: an unknown, not "nothing"."""


def _billable_expenses(base, project_id, through, access):
    """Approved, unbilled, billable costs for this project up to a date.

    Unbillable expenses are skipped here and only here: they still posted
    to the books when they were approved, which is where a cost the
    client never sees belongs.
    """
    try:
        # access: role-only object (execute grant role:manager)
        rows = object_records.read_collection_records("expenses", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    except Exception as exc:
        # Read as "no expenses", the invoice went out with the hours alone
        # and the costs silently waited for a later one.
        raise Unreadable(f"expenses: {str(exc)[:160]}") from exc
    out = []
    for row in _billable_by(access, "expenses", access.fenced("expenses", rows)):
        if _text(row.get("status")) != "approved":
            continue
        if _text(row.get("invoice_id")):
            continue
        if not _truthy(row.get("billable")):
            continue
        if project_id and _text(row.get("project_id")) != project_id:
            continue
        incurred = _text(row.get("incurred_on"))[:10]
        if through and incurred and incurred > through:
            continue
        if _int(row.get("billable_amount_cents")) <= 0:
            continue
        out.append(row)
    return out


def _finished(header, total_cents, marker):
    """``header`` with what the end of a run writes onto it."""
    return {**header, "subtotal_cents": str(total_cents), "total_cents": str(total_cents),
            "notes": f"Generated by {ACTOR} [{marker}]"}


def _line_rows(invoice_id, buckets, expenses, grouping, owner, base, access):
    """The invoice's lines: one per group of time entries (in key order),
    then one per expense (never grouped: one receipt, one line; collapsing
    them would hide exactly what a client wants to see itemised)."""
    rows = []
    for key in sorted(buckets):
        group = buckets[key]
        amount = sum(_int(e.get("amount_cents")) for e in group)
        seconds = sum(_int(e.get("duration_seconds")) for e in group)
        rows.append({
            "id": object_ids.new_uuid4(),
            "invoice_id": invoice_id,
            "description": _describe(group, grouping, base, access),
            "quantity": object_rates.hours(seconds),
            "unit_price_cents": str(_int(group[0].get("hourly_rate_cents"))),
            "line_total_cents": str(amount),
            "owner_id": owner,
        })
    for expense in sorted(expenses, key=lambda e: (_text(e.get("incurred_on")), _text(e.get("id")))):
        amount = _int(expense.get("billable_amount_cents"))
        rows.append({
            "id": object_ids.new_uuid4(),
            "invoice_id": invoice_id,
            "description": _expense_description(expense),
            "quantity": "1",
            "unit_price_cents": str(amount),
            "line_total_cents": str(amount),
            "owner_id": owner,
        })
    return rows


def _expense_description(expense):
    incurred = _text(expense.get("incurred_on"))[:10]
    what = _text(expense.get("description")) or "Expense"
    markup = _int(expense.get("markup_bps"))
    if markup <= 0:
        return f"{incurred} {what} (at cost)"
    return f"{incurred} {what} (cost plus {markup / 100:g}%)"


def _group_key(entry, grouping):
    if grouping == "by_person":
        return _text(entry.get("owner_id")) or "unassigned"
    if grouping == "by_task":
        return _text(entry.get("task_id")) or "unassigned"
    return _text(entry.get("id"))


def _describe(entries, grouping, base, access):
    """One line's worth of English.

    A T&M line names the work, the hours and the rate, because the hours
    are the whole argument for the number. A client who cannot see what
    they are paying for can only dispute the total.
    """
    first = entries[0]
    seconds = sum(_int(e.get("duration_seconds")) for e in entries)
    increment = 0  # already applied per entry at approval
    worked_hours = object_rates.hours(seconds, increment)
    rates = {_int(e.get("hourly_rate_cents")) for e in entries}
    rate_note = (f" at {rates.pop() / 100:.2f}/hr" if len(rates) == 1 else
                 " at mixed rates")

    if grouping == "by_person":
        who = _text(first.get("owner_id")) or "Unassigned"
        return f"{who}: {worked_hours} hours{rate_note}"
    if grouping == "by_task":
        task = _text(first.get("task_id")) or "Unassigned"
        title = _lookup(base, "tasks", task, "title", access) or task or "Work"
        return f"{title}: {worked_hours} hours{rate_note}"
    notes = _text(first.get("notes"))
    worked_on = _text(first.get("started_at"))[:10]
    label = notes or _lookup(base, "tasks", _text(first.get("task_id")), "title", access) or "Work"
    return f"{worked_on} {label}: {worked_hours} hours{rate_note}"


def _lookup(base, collection, record_id, field, access):
    if not record_id:
        return ""
    try:
        # access: role-only object (execute grant role:manager)
        row = object_records.get_collection_record(collection, record_id, base_dir=base)
    except Exception:
        return ""
    if not access.within_requires("read", collection, row or {}):
        return ""
    return _text((row or {}).get(field))


def _linked_user(base, contact):
    """The user id the contact's ``linked_user_id`` links it to, when that user
    exists and is active, else "".

    ``contacts.linked_user_id`` (app-contacts 0.4.0) is set by staff alone
    (role:manager, role:owner, admin), never by the contact's owner, so it
    is the one link from a contact to an account that the person the
    contact names cannot have written themselves. An EMAIL is never used:
    a contact's email is unverified text its owner may edit, and matching
    it to a sign-in let a plain project member own a client's invoice by
    typing their own address on the contact (the B3 security review,
    HIGH). A link to a user who is missing, suspended or deleted names
    nobody, and the invoice is then nobody's rather than a guess."""
    linked = _text((contact or {}).get("linked_user_id"))
    if not linked:
        return ""
    try:
        user = object_identity.get_user(linked, base_dir=base)
    except Exception:
        return ""
    if _text(user.get("status")) != object_identity.ACTIVE_STATUS:
        return ""
    return _text(user.get("user_id")) or ""


def _ownership(request, base, access):
    """Who owns the invoice and who raised it: (owner, raised_by, customer_user,
    refusal).

    The owner's decision B3a (2026-12-06): a machine-raised time-and-materials
    invoice is OWNED BY THE CUSTOMER it bills, as checkout's and the
    subscription biller's are, because own-row rules are how a customer sees
    their invoice; the manager who raised it is recorded in ``raised_by``.
    0.24.1 made the raising manager the owner (commit 034e98a's choice, which
    the owner decided against), and before that the body's owner_id won
    outright or else whoever logged the first billed hour owned the client's
    invoice.

    The customer is the contact ``customer_id`` names -- asked first, as the
    record API asks relation.requires read, so the caller names only a
    contact they may read and that exists -- and the customer's account is
    the active user the contact's ``linked_user_id`` links it to (_linked_user), a
    link only staff may set. Never an email: a contact's email is
    unverified and its owner may edit it (the B3 security review, HIGH).
    A contact with no such link (most consultancy clients never sign in)
    gives an invoice owned by nobody: staff reach it by role and the
    customer by the /pay link. A contact that resolves to the CALLER is
    refused: an invoice a manager raises is never their own.

    An ``owner_id`` in the body: a non-admin may only repeat the customer's
    own account (anything else is a 403 naming owner_id, nothing billed); an
    admin, or an in-process caller (no ``_identity``), names the owner
    outright, as before.
    """
    asked = _text(request.get("owner_id"))
    in_process = "_identity" not in request
    identity = request.get("_identity") or {}
    caller = _text(identity.get("user_id"))
    raised_by = _text(request.get("raised_by")) if in_process else caller
    customer_id = _text(request.get("customer_id"))
    customer_user = ""
    if customer_id:
        contact = access.get("contacts", customer_id)
        if contact is None and in_process:
            try:
                # access: in-process job, no request subject (the caller names the contact itself)
                contact = object_records.get_collection_record("contacts", customer_id, base_dir=base)
            except Exception:
                contact = None
        customer_user = _linked_user(base, contact)
    privileged = in_process or identity.get("auth_method") == "admin_token" or access.is_admin
    if asked and asked != customer_user and not privileged:
        return "", raised_by, customer_user, {
            "status": 403, "code": "forbidden", "field": "owner_id",
            "error": ("owner_id names somebody other than the customer. A time-and-materials "
                      "invoice is owned by the customer it bills (the account the contact's "
                      "user_id links it to); leave owner_id out. Nothing was billed.")}
    owner = asked if (asked and privileged) else customer_user
    if owner and owner == caller and not privileged:
        return "", raised_by, customer_user, {
            "status": 403, "code": "forbidden", "field": "customer_id",
            "error": ("That contact is linked to your own account. An invoice you raise is owned "
                      "by the customer it bills, never by you. Nothing was billed.")}
    return owner, raised_by, customer_user, None


def POST(request):
    base = _base_dir()
    # invoices.customer_id declares relation.requires read: the record API
    # lets a caller name only a contact they may read. Asked before
    # anything is read or written; a hidden contact and a missing one get
    # its one 400.
    # Over HTTP the caller; in process (no _identity) anonymous, which only a
    # require for `public` could fence.
    access = object_access.Access(request.get("_identity"), base_dir=base)
    refusal = access.relation_refusal(
        "invoices", {"customer_id": _text(request.get("customer_id"))})
    if refusal:
        status, answer = refusal
        return {**answer, "status": status}
    owner, raised_by, _customer, refusal = _ownership(request, base, access)
    if refusal:
        return refusal
    project_id = _text(request.get("project_id"))
    through = _text(request.get("through_date"))[:10] or date.today().isoformat()
    dry_run = _truthy(request.get("dry_run"))
    grouping = _text(request.get("grouping")) or _setting(
        base, "billing.tm_line_grouping", "detail", access)
    if grouping not in GROUPINGS:
        return {"status": 400,
                "error": f"grouping must be one of {', '.join(GROUPINGS)}"}

    try:
        entries = _billable_entries(base, project_id, through, access)
        if entries is None:
            return {"ok": True, "skipped": "time tracking not installed (time_logs absent)"}
        expenses = _billable_expenses(base, project_id, through, access)
    except Unreadable as exc:
        return {"status": 503,
                "error": (f"What is billable could not be read ({exc}), so no "
                          f"invoice was raised: one raised now could leave out "
                          f"work or costs the client owes. Try again once it "
                          f"is readable.")}
    if not entries and not expenses:
        return {"ok": True, "invoiced": 0,
                "note": "no approved, unbilled time or expenses in range"}

    buckets = {}
    for entry in entries:
        buckets.setdefault(_group_key(entry, grouping), []).append(entry)

    time_cents = sum(_int(e.get("amount_cents")) for e in entries)
    expense_cents = sum(_int(e.get("billable_amount_cents")) for e in expenses)
    total_cents = time_cents + expense_cents
    if dry_run:
        return {"ok": True, "would_invoice": len(entries) + len(expenses),
                "time_entries": len(entries), "expenses": len(expenses),
                "lines": len(buckets) + len(expenses),
                "time_cents": time_cents, "expense_cents": expense_cents,
                "total_cents": total_cents, "through_date": through,
                "grouping": grouping}

    customer_name = (_text(request.get("customer_name"))
                     or _lookup(base, "projects", project_id, "name", access)
                     or "Customer")
    due_days = _int(_setting(base, "billing.invoice_due_days", "14", access), 14)
    invoice_id = object_ids.new_uuid4()
    marker = f"time_logs:{project_id or 'all'}:{through}"

    header = {
        "id": invoice_id,
        "customer_id": _text(request.get("customer_id")),
        "customer_name": customer_name,
        "customer_email": _text(request.get("customer_email")),
        "status": "draft",
        "issue_date": through,
        "due_date": (date.fromisoformat(through)
                     + timedelta(days=due_days)).isoformat(),
        "subtotal_cents": "0",
        "total_cents": "0",
        "notes": (f"Generated by {ACTOR} [{marker}] -- INCOMPLETE: the run "
                  "that raised this draft did not finish; check its lines "
                  "against the time entries that point at it"),
        "owner_id": owner,
        "raised_by": raised_by,
    }
    # The header as created and as finished, and every line, as this run
    # plans them, must be inside the caller's require rules, asked before
    # anything is claimed or written; each write below checks its own final
    # row again (row_check). The plan bills every entry read: a claim lost to
    # another run can only bill less.
    finished = _finished(header, total_cents, marker)
    planned = _line_rows(invoice_id, buckets, expenses, grouping, owner, base, access)
    if not (access.within_requires("create", "invoices", header)
            and access.within_requires("update", "invoices", finished)
            and all(access.within_requires("create", "invoice_lines", row) for row in planned)):
        return {"status": 403, "error": ("A required condition refuses this invoice for you. "
                                         "Nothing was billed.")}
    number = _claim_number(base, header, f"TM-{(project_id or 'ALL')[:8]}-{through}", access)
    if number is None:
        return {"status": 409,
                "error": ("Could not find a free invoice number for this run; "
                          "nothing was billed.")}

    claimed_entries, claim_error = _claim_all(base, "time_logs", entries, invoice_id, access)
    claimed_expenses, expense_error = (
        _claim_all(base, "expenses", expenses, invoice_id, access)
        if claim_error is None else ([], None))
    claim_error = claim_error or expense_error
    if not claimed_entries and not claimed_expenses:
        try:
            # access: rollback: invoice_id was created by this request
            object_records.delete_collection_record(
                "invoices", invoice_id, base_dir=base, actor=ACTOR)
        except Exception:
            pass
        if claim_error:
            return {"status": 409,
                    "error": f"Could not claim the entries: {claim_error}"}
        return {"ok": True, "invoiced": 0,
                "note": ("another run billed these entries first; nothing "
                         "is left to invoice")}

    buckets = {}
    for entry in claimed_entries:
        buckets.setdefault(_group_key(entry, grouping), []).append(entry)
    time_cents = sum(_int(e.get("amount_cents")) for e in claimed_entries)
    expense_cents = sum(_int(e.get("billable_amount_cents")) for e in claimed_expenses)
    total_cents = time_cents + expense_cents

    lines = 0
    for row in _line_rows(invoice_id, buckets, claimed_expenses, grouping, owner, base, access):
        # access: role-only object (execute grant role:manager)
        object_records.create_collection_record(
            "invoice_lines", row, base_dir=base, actor=ACTOR,
            row_check=access.row_check("create", "invoice_lines"))
        lines += 1

    # access: role-only object (execute grant role:manager)
    object_records.update_collection_record(
        "invoices", invoice_id,
        _finished({}, total_cents, marker),
        base_dir=base, actor=ACTOR,
        row_check=access.row_check("update", "invoices"))

    result = {"ok": True, "invoiced": 1, "invoice_id": invoice_id,
              "number": number, "owner_id": owner, "raised_by": raised_by,
              "entries_billed": len(claimed_entries),
              "expenses_billed": len(claimed_expenses),
              "lines": lines, "time_cents": time_cents,
              "expense_cents": expense_cents,
              "total_cents": total_cents, "through_date": through,
              "grouping": grouping}
    skipped = (len(entries) - len(claimed_entries)) + (len(expenses) - len(claimed_expenses))
    if not owner:
        result["owner_note"] = ("The customer contact is not linked to an active account "
                                "(contacts.linked_user_id, set by staff), so no customer account "
                                "owns this invoice: staff reach it by "
                                "role and the customer by its pay link.")
    if claim_error:
        result["warning"] = (f"stopped claiming after an error ({claim_error}); "
                             "the entries not on this invoice are still unbilled "
                             "and the next run picks them up")
    elif skipped:
        result["note"] = (f"{skipped} entr{'y' if skipped == 1 else 'ies'} "
                          "seen at the start were billed by another run first")
    return result


MAX_NUMBER_SUFFIX = 99


def _claim_number(base, header, base_number, access):
    """Write the header under the first free number: base, base-2, ...

    The unique key on number_key makes the write itself the claim. A number
    already on ANY invoice (a hand-typed one, or one generated before the
    key existed) is skipped as well, by reading -- advisory, since typed
    numbers are not constrained, but it keeps old duplicates from growing.
    Returns the number, or None when every candidate is taken.
    """
    candidates = {base_number if n == 1 else f"{base_number}-{n}"
                  for n in range(1, MAX_NUMBER_SUFFIX + 1)}
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        invoices = object_records.read_collection_records("invoices", base_dir=base)
    except object_collections.CollectionNotFoundError:
        invoices = []
    except Exception:
        invoices = []
    # Number allocation: every invoice is read, so a number held by one a
    # require rule hides is not handed out again; one of those holding a
    # candidate number refuses the run.
    holding = [r for r in invoices if _text(r.get("number")) in candidates]
    access.refuse_if_fenced("invoices", holding)
    taken = {_text(r.get("number")) for r in holding}
    for n in range(1, MAX_NUMBER_SUFFIX + 1):
        number = base_number if n == 1 else f"{base_number}-{n}"
        if number in taken:
            continue
        try:
            # access: role-only object (execute grant role:manager)
            object_records.create_collection_record(
                "invoices", {**header, "number": number, "number_key": number},
                base_dir=base, actor=ACTOR, preserve_read_only=True,
                row_check=access.row_check("create", "invoices"))
        except object_records.UniqueConstraintError:
            continue
        return number
    return None


def _claim_all(base, collection, rows, invoice_id, access):
    """Compare-and-set each row to billed on this invoice. Returns the rows
    this run won, and the first unexpected error (claiming stops there)."""
    won = []
    for row in rows:
        try:
            # access: role-only object (execute grant role:manager)
            object_records.update_collection_record(
                collection, row["id"],
                {"status": "billed", "invoice_id": invoice_id},
                base_dir=base, actor=ACTOR,
                expected_rev=object_records.compute_record_rev(row),
                row_check=access.row_check("update", collection))
        except (object_records.VersionConflictError,
                object_records.RecordNotFoundError):
            continue            # another run (or an edit) got there first
        except object_access.MUST_ESCAPE:
            raise
        except Exception as exc:
            return won, str(exc)[:200]
        won.append(row)
    return won, None
