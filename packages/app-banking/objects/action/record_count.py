"""action_record_count -- reconcile the accounts nobody sends a statement for.

POST {value_account_id, counted_minor, counted_on?, witnessed_by?, notes?}

A till, a petty-cash box, a safe: real money, and no third party will ever
send you a statement about it. The only evidence available is that someone
counted it. That makes this the weakest reconciliation in the system and
the one most worth doing honestly, because a drawer is where a slow leak
hides best.

Three things follow from that, and they are the whole object:

1. **The count is evidence, so it is a record** -- who counted, who
   witnessed, what the books said at that moment (stamped, #1), and the
   variance. Append-only: a count is an observation, not a figure to
   revise (#8).
2. **A witness can be required.** value_accounts.requires_second_attestor
   refuses a self-certified count outright, because the person counting the
   till is usually the person who could take from it. This is the oldest
   control in retail and it is one field.
3. **A variance composes a real journal.** Cash over/short is an expense a
   business genuinely incurs; booking it keeps the ledger equal to reality
   and makes the leak visible as a number that accumulates. Pretending the
   drawer always balances is how years go by.

The count row is written FIRST, the variance journal second, and the link
between them last. Until 2026-11-28 the journal came first: when the count
write then failed, a posted cash-over/short journal stood in the books with
no count to explain it, and a retry saw variance 0 and never linked it
(bug-reports/2026-11-28-06-14-50-CST-record-count-orphan-journal). Now:

- count write fails -> nothing was written; the error says so.
- journal fails -> the count (a real observation) stays, journal_id blank,
  and the error says the variance was NOT booked. The books still say what
  they said, so the next count sees the same variance and books it once.
- link write fails -> the journal is posted and its generated_from
  (value_account_counts/{count_id}) names the count, so nothing is orphaned;
  the answer carries a warning.

Two counts against the same books book one variance. A double click, or
two people counting one drawer at once, used to read the same book balance
and BOTH post the shortage, so a 2.50 short till lost 5.00 in the books.
A count that books a variance now stamps `book_basis` -- a fingerprint of
the posted lines its book balance was folded from -- and
value_account_counts declares it unique per account, inside the write
lock. The second count against the same books is refused (409) before it
books anything; once the first journal posts, the books have moved and a
recount gets a new basis. A count whose journal then fails clears its
basis, so the recount that books it is not refused.

Counts recorded before that (free-text witnessed_by, no witness_status)
are kept exactly as stored and read as `unchecked` (witness_status() here):
self-certified, never meeting a second-attestor requirement, and not
confirmable -- the name was typed, and nobody can say now who it meant.

A named witness is a claim until the witness confirms it (2026-12-02).
`witnessed_by` used to be any text: a closer could pocket cash, type a
colleague's name, and the books showed a witnessed shortage that wrongly
implicated the colleague. Now:

- `witnessed_by` is the user id of another ACTIVE user (object_identity,
  the same users the sign-in reads; ids only -- a display name or email is
  not looked up). An unknown, inactive or same-person witness (the counter's
  own id, display name or email), or one from another identity account
  than the counter's, gets ONE refusal that does not say which it was, and
  nothing is recorded.
- The count is still recorded and its variance still booked at once: the
  platform records and warns, it does not hold up the books. But the row
  says `witness_status: named`, the answer rates it as self-certified
  ("weak"), and an account that requires a second attestor reports that
  requirement UNMET -- until the named user, signed in as themselves,
  states the same figure through action_confirm_count.
- Accounts that do not require a witness, counted without one, behave as
  before.

Structurally this is the same verb as action_apply_count in app-catalog:
count the thing, compare to the derived book figure, write ONE compensating
record for the difference. Inventory shrinkage and cash shortage are the
same event in different denominations, and they book the same way.
"""

import hashlib
import os
from datetime import date

import object_finance
import object_access
import object_identity
import object_ids
import object_money
import object_records

ACTOR = "action_record_count"

COUNTABLE_KINDS = ("cash_box", "metal", "gift_card", "other")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and str(row.get("value") or "").strip():
                return row["value"].strip()
    except Exception:
        pass
    return default


def _book_balance_minor(base, fin_account_id, as_of, *, access):
    """What the ledger says this account holds, over POSTED journals only.

    Same fold and same posted-only rule the trial balance and the bank
    reconciliation use -- an asset account, so debits increase it.
    """
    return _book_state(base, fin_account_id, as_of, access=access)[0]


def _book_state(base, fin_account_id, as_of, *, access):
    """(balance, basis): the balance, and a fingerprint of exactly which
    posted lines it was folded from -- the claim key that stops two counts
    against the same books from both booking the variance."""
    if not fin_account_id:
        return None, ""
    # The book balance decides the variance this count books and is its
    # claim key: a balance over only the rows a require lets the caller see
    # would book the wrong variance. So every posted row is read, and a
    # count whose evidence the caller may not see is refused.
    # access: gate evidence (unfenced; refuses if any row is fenced)
    journals = [j for j in object_records.read_collection_records("fin_journals", base_dir=base)
                if j.get("status") == "posted"
                and (not as_of or (j.get("date") or "") <= as_of)]
    posted = {j.get("id") for j in journals}
    debits = credits = 0
    folded = []
    lines = []
    # access: gate evidence (unfenced; refuses if any row is fenced)
    for line in object_records.read_collection_records("fin_journal_lines", base_dir=base):
        if line.get("journal_id") not in posted or line.get("account_id") != fin_account_id:
            continue
        lines.append(line)
        debits += int(line.get("debit_cents") or 0)
        credits += int(line.get("credit_cents") or 0)
        folded.append(str(line.get("id") or ""))
    access.refuse_if_fenced("fin_journal_lines", lines)
    access.refuse_if_fenced("fin_journals", [j for j in journals
                                             if j.get("id") in {l.get("journal_id") for l in lines}])
    basis = hashlib.sha256(
        f"{fin_account_id}|{as_of}|{','.join(sorted(folded))}".encode()).hexdigest()
    return debits - credits, basis


def _release_basis(base, count_id, *, access):
    """A count whose variance was NOT booked gives up its claim on the
    books, so the recount that books it is not refused as a duplicate."""
    try:
        # access: claim clear (same row and field this request claimed)
        object_records.update_collection_record(
            "value_account_counts", count_id, {"book_basis": ""},
            base_dir=base, actor=ACTOR, preserve_read_only=True)
    except Exception:
        pass


WITNESS_REFUSED = ("witnessed_by must be the user id of another active user "
                   "who signs in to this server, not the person counting. "
                   "Nothing was recorded.")


def _requires_witness(account):
    return str(account.get("requires_second_attestor") or "").lower() in ("true", "1", "yes")


def _witness_refusal(base, identity, witnessed_by):
    """None when `witnessed_by` names another active user, else (status, error).

    Matched by user id only, exactly. Every reason a name is refused --
    nobody by that id, a disabled or pending user, the counter by id or by
    their own display name or email, a user in another identity account --
    gets the same answer, so the refusal says nothing about who exists
    beyond what a signed-in user can already find out.
    """
    caller = str(identity.get("user_id") or "")
    if witnessed_by.casefold() == caller.casefold():
        return 409, WITNESS_REFUSED
    try:
        witness = object_identity.get_user(witnessed_by, base_dir=base)
    except (LookupError, ValueError):
        return 409, WITNESS_REFUSED
    except OSError:
        return 503, ("The user list could not be read, so the witness cannot be "
                     "checked. Nothing was recorded; try again.")
    if witness.get("status") != object_identity.ACTIVE_STATUS:
        return 409, WITNESS_REFUSED
    if str(witness.get("user_id") or "") == caller:
        return 409, WITNESS_REFUSED
    try:
        me = object_identity.get_user(caller, base_dir=base)
    except (LookupError, ValueError, OSError):
        me = {}
    # The counter's own name in the witness box: refused even when it
    # happens to be somebody else's user id.
    mine = {str(me.get(k) or "").strip().casefold() for k in ("display_name", "email")}
    if witnessed_by.casefold() in mine - {""}:
        return 409, WITNESS_REFUSED
    caller_account = str(identity.get("account_id") or me.get("account_id") or "")
    if caller_account and str(witness.get("account_id") or "") != caller_account:
        return 409, WITNESS_REFUSED
    return None


#: witness_status read for a count that names a witness but has no status:
#: one recorded before value_account_counts v4 (2026-12-02), when
#: witnessed_by was free text nobody checked. Such rows are NOT rewritten
#: (a count is evidence, appended once): they are read as unchecked, which
#: rates as self-certified and never meets a second-attestor requirement,
#: and nobody can confirm them (action_confirm_count).
LEGACY_UNCHECKED = "unchecked"


def witness_status(row):
    """The witness status a count reads as: its stored witness_status, or
    LEGACY_UNCHECKED for an old row that names a witness without one."""
    status = str(row.get("witness_status") or "")
    if not status and str(row.get("witnessed_by") or "").strip():
        return LEGACY_UNCHECKED
    return status


def witness_summary(account, row):
    """What the count's witness evidence is worth now: the assurance and,
    for an account that requires a second attestor, whether that is met."""
    status = witness_status(row)
    confirmed = status == "confirmed"
    required = _requires_witness(account)
    assurance = object_money.assurance_for("physical_count", witnessed=confirmed)
    if not row.get("witnessed_by"):
        return {"assurance": assurance}     # self-certified, as it always was
    return {
        "assurance": assurance,
        "witness": {
            "user_id": str(row.get("witnessed_by") or ""),
            "status": status or "none",
            "second_attestor_required": required,
            "second_attestor_met": confirmed if required else None,
        },
    }


def POST(request):
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id") or ""
    if not user_id:
        return {"status": 403, "error": "Sign in to record a count."}

    account_id = str(request.get("value_account_id") or "").strip()
    if not account_id:
        return {"status": 400, "error": "value_account_id is required."}
    try:
        counted = int(request.get("counted_minor"))
    except (TypeError, ValueError):
        return {"status": 400,
                "error": "counted_minor is required, as a whole number of the "
                         "denomination's smallest unit."}
    if counted < 0:
        return {"status": 400, "error": "A count cannot be negative."}

    base = _base_dir()
    # The account is the unit of access: asked of the permission engine (the
    # same answer the value_accounts API gives), not "has an owner who is not
    # me", which let anybody act on an account that had no owner. A refused
    # account reads exactly like a missing one.
    account = object_access.Access(identity, base_dir=base).get(
        "value_accounts", account_id, action=object_access.UPDATE)
    if account is None:
        return {"status": 404, "error": f"Value account not found: {account_id}"}

    if (account.get("verification") or "") != "physical_count":
        return {"status": 409,
                "error": (f"This account is verified by "
                          f"{account.get('verification') or 'nothing'}, not by counting. "
                          "Import its statement instead, or change how the account is "
                          "verified if it really is counted by hand.")}

    witnessed_by = str(request.get("witnessed_by") or "").strip()
    if _requires_witness(account) and not witnessed_by:
        return {"status": 409,
                "error": ("This account requires a witness: a count of it is only "
                          "evidence if a second person attests. Pass witnessed_by, "
                          "the user id of the second person; they then confirm the "
                          "figure from their own sign-in.")}
    if witnessed_by:
        refused = _witness_refusal(base, identity, witnessed_by)
        if refused:
            return {"status": refused[0], "error": refused[1]}

    counted_on = str(request.get("counted_on") or "").strip() or date.today().isoformat()
    fin_account_id = account.get("fin_account_id") or ""
    book_balance, book_basis = _book_state(base, fin_account_id, counted_on, access=access)
    variance = None if book_balance is None else counted - book_balance

    over_short = ""
    if variance:
        over_short = _setting(base, "reconcile.journal.cash_over_short_account")
        if not over_short:
            return {"status": 409,
                    "error": ("A variance needs somewhere to go: set app_settings "
                              "reconcile.journal.cash_over_short_account first. "
                              "Cash over/short is a real expense and must not be "
                              "silently dropped.")}

    count_id = object_ids.new_uuid4()
    record = {
        "id": count_id,
        "value_account_id": account_id,
        "counted_on": counted_on,
        "counted_minor": str(counted),
        "book_balance_minor": "" if book_balance is None else str(book_balance),
        "variance_minor": "" if variance is None else str(variance),
        "counted_by": user_id,
        "witnessed_by": witnessed_by,
        # Named is not witnessed: only the named user's own confirmation
        # (action_confirm_count) lifts the count out of self-certification.
        "witness_status": "named" if witnessed_by else "",
        "journal_id": "",
        # Only a count that books something claims the books it read.
        "book_basis": book_basis if variance else "",
        "notes": str(request.get("notes") or "").strip(),
        "owner_id": account.get("owner_id") or user_id,
    }
    if account.get("entity_id"):
        record["entity_id"] = account["entity_id"]
    # The evidence first: if this write fails, nothing has been booked.
    try:
        # access: system write for the account read through Access above
        object_records.create_collection_record(
            "value_account_counts", record, base_dir=base, actor=ACTOR,
            preserve_read_only=True, row_check=access.row_check("create", "value_account_counts"))
    except object_records.UniqueConstraintError as exc:
        return {"status": 409, "count_id": exc.existing_id,
                "error": ("Another count of this account was just recorded "
                          f"against the same books ({exc.existing_id}) and is "
                          f"booking the same variance of {variance}. Nothing "
                          "was booked for this one; count again if the drawer "
                          "still disagrees.")}

    journal = None
    journal_id = ""
    warning = None
    if variance:
        amount = abs(variance)
        shortage = variance < 0
        try:
            journal = object_finance.compose_posted_journal(
                base,
                generated_from=f"value_account_counts/{count_id}",
                date=counted_on,
                description=(f"Cash {'shortage' if shortage else 'overage'} on "
                             f"{account.get('name') or account_id} ({counted_on})"),
                lines=[
                    {"account_id": over_short if shortage else fin_account_id,
                     "debit_cents": amount, "credit_cents": 0},
                    {"account_id": fin_account_id if shortage else over_short,
                     "debit_cents": 0, "credit_cents": amount},
                ],
                owner_id=account.get("owner_id") or user_id,
                entity_id=account.get("entity_id", ""),
                actor=ACTOR,
            )
        except Exception as exc:
            _release_basis(base, count_id, access=access)
            return {"status": 500, "count_id": count_id,
                    "error": (f"The count was recorded ({count_id}) but its "
                              f"variance of {variance} was NOT booked: "
                              f"{str(exc)[:200]}. The books are unchanged, so "
                              "the next count will show the same variance and "
                              "book it.")}
        journal_id = journal.get("journal_id", "") if journal.get("ok") else ""
        if not journal_id:
            # compose refused (unusable amounts) or skipped (books unreadable):
            # the variance is not in the books, and a 200 would say it was.
            _release_basis(base, count_id, access=access)
            return {"status": 409, "count_id": count_id, "journal": journal,
                    "error": (f"The count was recorded ({count_id}) but its "
                              f"variance of {variance} was NOT booked: "
                              f"{journal.get('error') or journal.get('skipped')}.")}
        if journal_id:
            try:
                # access: system write for the account read through Access above
                object_records.update_collection_record(
                    "value_account_counts", count_id, {"journal_id": journal_id},
                    base_dir=base, actor=ACTOR, row_check=access.row_check("update", "value_account_counts"))
            except object_access.MUST_ESCAPE:
                raise
            except Exception as exc:
                warning = (f"journal {journal_id} was booked, but linking it to "
                           f"the count failed ({str(exc)[:120]}); the journal's "
                           f"generated_from still names this count")

    return {
        "status": 200,
        "count_id": count_id,
        "counted_minor": counted,
        "book_balance_minor": book_balance,
        "variance_minor": variance,
        "journal": journal,
        **witness_summary(account, record),
        **({"witness_note": (f"{witnessed_by} is named as witness but has not "
                             "confirmed: until they sign in and confirm the same "
                             "figure (action_confirm_count), this count is "
                             "self-certified.")} if witnessed_by else {}),
        "note": ("counted balance agrees with the books" if variance == 0 else
                 "no book account set, so no variance could be computed"
                 if variance is None else None),
        **({"warning": warning} if warning else {}),
    }
