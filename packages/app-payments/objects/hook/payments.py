"""Pre-write hook for payments: the overpayment gate, and a payment that
stays what it was when it was recorded.

**The ceiling.** A payment may not take an invoice past what it is worth:
received payments minus refunds plus this payment must stay <= the
invoice's ceiling. Configurable via app_settings key
`payments.overpayment_policy` ("reject", the default, or "allow" for shops
that keep customer credit balances). amount_cents must be positive (the
schema's `validation.min` says the same thing to every other writer).

**What the ceiling is, and why it is not just invoices.total_cents.** That
field is a cache: the invoice_totals handler stamps it from the lines, it
is best-effort and off on a stock install, and it is an ordinary
owner-writable field. A gate that capped against it authorised 10000
against an invoice whose one line had been cut to 4000 while the handler
was not running, and 999999 against a 4000 invoice whose owner typed the
total. AGENTS.md: a gate must sum the evidence, not read the cache. So:

- When the invoice HAS lines, the ceiling is the smaller of the stamped
  total and what the lines say (subtotal via object_lines, plus tax). A
  stale or typed total can only lower it.
- Tax can live on the lines (a rate per line) or on the document
  (invoices.tax_cents, computed once at checkout). Which one is
  authoritative when both are present is an open decision this hook does
  not take: it allows the LARGER of the two, so it can never refuse the
  total a customer was actually quoted. The stamped total still bounds it.
- When the invoice has NO lines, the stamped total is the only statement
  of what is owed and is the ceiling. (A total that was never stamped
  reads 0 and refuses every payment -- closed, as before.)
- A total or tax that does not parse refuses. It used to pass.

**Recorded money does not change.** The gate above ran on create only,
while the owner could PUT and DELETE: 9000 on a 10000 invoice became
50000 by an edit; a payment refunded in full was lowered to 100; a
refunded payment was deleted from under its refund. docs/logic-decisions.md
#3 -- money never mutates, it moves -- is now what the hook does:

- Somebody who is not an admin may change only `status` (the schema's
  transitions allow received -> bounced, nothing else) and `notes`. The
  amount, the invoice it is against, the date, method and reference are
  the record of what happened. A correction is a refund, or a bounce and
  a new payment.
- Nobody but an admin may delete a payment.
- An admin may do both, because somebody has to be able to repair a
  mistyped ledger -- but through the same invariants: the amount stays
  positive, never drops below what has been refunded against it, never
  takes its invoice past the ceiling; a payment with refunds cannot be
  re-pointed or deleted (delete the refunds first -- deliberately two
  acts).

This position is the conservative one, taken because the owner had not
decided otherwise. Loosening it is one edit to _OWNER_EDITABLE.

Trusted server-side writers (the Stripe webhook, checkout's gift-card
payment, resolve_bank_line's bounce) go through object_records and do not
reach this hook, by design: they record money that has already moved.

**Two payments at once.** A hook runs before the write lock, so by itself
the ceiling is advisory: two payments of 6000 on a 10000 invoice,
submitted at the same instant, each read the ledger without the other and
both passed. What closes that for every writer that comes through this
hook is `invoice_seq` plus the schema's unique constraint on it per
invoice, which object_records checks INSIDE the lock:

- On the read that sums what has been received, the hook also takes the
  highest invoice_seq among that invoice's payments, and stamps the new
  payment with the next one.
- If another payment for the invoice landed after that read, it took that
  number, and this write is refused (409 unique_violation) instead of
  landing on a balance it never saw. The caller re-reads and tries again.
- So a payment that lands was checked against exactly the sequenced
  payments on file when it landed: sequence numbers are handed out in
  order with no gaps, a number is free only to a writer whose read saw
  every earlier one, and nothing landed between that read and the write
  or the number would be gone.

What it does not cover, stated so nobody assumes more: payments written
below this hook (the Stripe webhook and checkout record money that has
already moved, with no sequence number, and are not checked against a
ceiling at all); an admin's edit of an amount, which is re-checked but not
re-sequenced; an admin deleting or moving a numbered payment, which frees
its number for a write already in flight to take without having seen
everything; and the invoice itself changing underneath (a line lowered
while a payment is in flight), which lives in another collection. The field is server-owned in effect: a
client's value is always overwritten or blanked on create, and nobody may
edit it.

Every read fails CLOSED: a collection that cannot be read is a 503, never
"nothing there".
"""

import os

import object_collections
import object_lines
import object_records

SEQ = "invoice_seq"

# What the person who recorded a payment may still change. An allow-list,
# so a field added to the schema later is frozen until somebody decides
# otherwise.
_OWNER_EDITABLE = {"status", "notes"}

_MISSING = (object_records.RecordNotFoundError,
            object_collections.CollectionNotFoundError,
            object_records.InvalidRecordIdError)


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _stored(value):
    return "" if value is None else str(value)


def _is_admin(request):
    roles = (request.get("subject") or {}).get("roles") or []
    return "admin" in roles


def _setting(key, default):
    # Unreadable settings fall back to the default, and the default is
    # "reject": the closed direction.
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=_base_dir()):
            if row.get("key") == key and row.get("value"):
                return row["value"]
    except Exception:
        pass
    return default


def _unreadable(what):
    return {"error": (f"{what} could not be read, so this payment cannot be checked "
                      "against what has already been recorded. Nothing was changed."),
            "status": 503}


def _cents(value):
    """Integer cents, blank reads 0. Raises ValueError on anything else:
    the callers decide what an unreadable amount means, and it is never
    'skip this row'."""
    text = _text(value)
    return int(text) if text else 0


def _invoice_ceiling(invoice, base):
    """(ceiling_cents, None) or (None, refusal). See the module docstring."""
    invoice_id = _text(invoice.get("id"))
    try:
        stamped = _cents(invoice.get("total_cents"))
        document_tax = _cents(invoice.get("tax_cents"))
    except ValueError:
        return None, {
            "error": (f"Invoice {invoice_id} has a total or tax that is not a whole number "
                      f"of cents ({invoice.get('total_cents')!r}, {invoice.get('tax_cents')!r}), "
                      "so nothing can say what it is worth. Correct the invoice first."),
            "status": 409}

    try:
        rows = object_records.read_collection_records("invoice_lines", base_dir=base)
    except object_collections.CollectionNotFoundError:
        rows = []                  # no line collection installed: no lines exist
    except Exception:
        return None, _unreadable("Invoice lines")
    lines = [row for row in rows if row.get("invoice_id") == invoice_id]
    if not lines:
        return stamped, None

    folded = object_lines.totals(lines)
    evidence = folded["subtotal_cents"] + max(folded["tax_cents"], document_tax)
    return min(stamped, evidence), None


def _refunds_of(payment_id, base):
    """(how many refunds point at one payment, their cents, None) or
    (None, None, refusal)."""
    try:
        rows = object_records.read_collection_records("refunds", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return 0, 0, None
    except Exception:
        return None, None, _unreadable("Refunds")
    count = total = 0
    for row in rows:
        if row.get("payment_id") != payment_id:
            continue
        count += 1
        try:
            total += _cents(row.get("amount_cents"))
        except ValueError:
            return None, None, {
                "error": (f"Refund {row.get('id')} has an unreadable amount; "
                          "correct it before changing the payment it refunds."),
                "status": 409}
    return count, total, None


def _over_ceiling(invoice_id, amount, base, *, exclude_id=""):
    """(refusal, None) when `amount` more on this invoice would pass its
    ceiling; otherwise (None, the next invoice_seq) -- taken from the SAME
    read of payments the sum was, which is the whole point of it. (None,
    None) when the invoice does not exist."""
    try:
        invoice = object_records.get_collection_record("invoices", invoice_id, base_dir=base)
    except _MISSING:
        return None, None  # relation validation owns a missing invoice
    except Exception:
        return _unreadable("The invoice"), None

    ceiling, refusal = _invoice_ceiling(invoice, base)
    if refusal:
        return refusal, None

    try:
        payments = object_records.read_collection_records("payments", base_dir=base)
    except Exception:
        return _unreadable("Payments"), None
    received = 0
    highest = 0
    for row in payments:
        if row.get("invoice_id") != invoice_id or (exclude_id and row.get("id") == exclude_id):
            continue
        try:
            highest = max(highest, int(_text(row.get(SEQ)) or 0))
        except ValueError:
            pass  # a legacy or hand-edited row with no usable number
        if (row.get("status") or "received") != "received":
            continue
        try:
            received += _cents(row.get("amount_cents"))
        except ValueError:
            # Skipping it would under-count what has been received and
            # widen the headroom: the open direction.
            return {"error": (f"Payment {row.get('id')} on invoice {invoice_id} has an "
                              "unreadable amount; correct it before recording more."),
                    "status": 409}, None

    try:
        refunds = object_records.read_collection_records("refunds", base_dir=base)
    except object_collections.CollectionNotFoundError:
        refunds = []
    except Exception:
        return _unreadable("Refunds"), None
    refunded = 0
    for row in refunds:
        if row.get("invoice_id") != invoice_id:
            continue
        try:
            refunded += _cents(row.get("amount_cents"))
        except ValueError:
            continue  # ignoring a refund only narrows the headroom

    remaining = ceiling - (received - refunded)
    if amount > remaining:
        return {
            "error": (
                f"Payment of {amount} cents exceeds the remaining balance of "
                f"{max(remaining, 0)} cents on invoice {invoice_id}. "
                "(Set app_settings payments.overpayment_policy=allow to permit "
                "customer credit balances.)"
            ),
            "status": 409,
        }, None
    return None, highest + 1


def _sequenced(record, number):
    """The answer for a write that passed: the record carrying the sequence
    number its ceiling check was made at, or carrying none when no check
    was made. Never the client's own value -- a number nobody handed out
    would let a later writer take one that looks free and is not."""
    wanted = str(number) if number else ""
    if _stored(record.get(SEQ)) == wanted:
        return None
    stamped = dict(record)
    stamped[SEQ] = wanted
    return {"record": stamped}


def _check_create(request):
    record = request.get("record") or {}

    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        return None  # schema validation reports the type error properly
    if amount <= 0:
        return {"error": "Payment amount must be a positive number of cents.", "status": 400}

    invoice_id = record.get("invoice_id")
    if ((record.get("status") or "received") != "received"
            or not invoice_id  # required + relation validation own this
            or _setting("payments.overpayment_policy", "reject") == "allow"):
        return _sequenced(record, None)  # no ceiling applies: nothing to serialize

    refusal, number = _over_ceiling(invoice_id, amount, _base_dir())
    if refusal:
        return refusal
    return _sequenced(record, number)


def _check_update(request):
    existing = request.get("existing") or {}
    record = request.get("record") or {}
    changes = request.get("changes") or {}
    payment_id = _text(existing.get("id") or record.get("id"))

    # A change is a submitted field whose value would differ: a form posts
    # everything it shows, and sending the amount back unchanged edits
    # nothing.
    changed = sorted(name for name in changes
                     if name != "id" and _stored(record.get(name)) != _stored(existing.get(name)))
    if not changed:
        return None

    if SEQ in changed and _is_admin(request):
        return {"error": (f"{SEQ} is the order payments landed on their invoice. The "
                          "server stamps it; it is not edited."), "status": 409}

    if not _is_admin(request):
        frozen = [name for name in changed if name not in _OWNER_EDITABLE]
        if frozen:
            return {"error": (
                f"A recorded payment is not edited ({', '.join(frozen)}): money moves, "
                "it does not mutate. Record a refund for what should not have been "
                "received, or mark this payment bounced and record the right one."),
                "status": 409}
        return None  # status is governed by the schema's transitions

    if not {"amount_cents", "invoice_id", "status"} & set(changed):
        return None

    base = _base_dir()
    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        return None  # schema validation reports the type error properly
    if amount <= 0:
        return {"error": "Payment amount must be a positive number of cents.", "status": 400}

    refunds, refunded, refusal = _refunds_of(payment_id, base)
    if refusal:
        return refusal
    if amount < refunded:
        return {"error": (f"Payment {payment_id} has {refunded} cents refunded against it "
                          f"and cannot be lowered to {amount}."), "status": 409}
    if "invoice_id" in changed and refunds:
        return {"error": (f"Payment {payment_id} has refunds, and each is stamped with the "
                          "invoice it was refunded on. Delete the refunds before moving "
                          "the payment to another invoice."), "status": 409}

    # A payment that stays on its invoice keeps its number. One that moves
    # takes the next number on the invoice it joins, or none if no ceiling
    # was checked there -- carrying its old number across could collide
    # with a payment that never had anything to do with it.
    moved = "invoice_id" in changed
    invoice_id = record.get("invoice_id")
    if ((record.get("status") or "received") != "received"
            or not invoice_id
            or _setting("payments.overpayment_policy", "reject") == "allow"):
        return _sequenced(record, None) if moved else None
    refusal, number = _over_ceiling(invoice_id, amount, base, exclude_id=payment_id)
    if refusal:
        return refusal
    return _sequenced(record, number) if moved else None


def _check_delete(request):
    existing = request.get("existing") or {}
    payment_id = _text(existing.get("id"))
    if not _is_admin(request):
        return {"error": ("A recorded payment is not deleted: money moves, it does not "
                          "mutate. Record a refund, or mark the payment bounced."),
                "status": 409}
    refunds, refunded, refusal = _refunds_of(payment_id, _base_dir())
    if refusal:
        return refusal
    if refunds:
        return {"error": (f"Payment {payment_id} has {refunded} cents of refunds pointing at "
                          "it. Deleting it would leave them refunding nothing; delete the "
                          "refunds first."), "status": 409}
    return None


def BEFORE_WRITE(request):
    action = request.get("action")
    if action == "create":
        return _check_create(request)
    if action == "update":
        return _check_update(request)
    if action == "delete":
        return _check_delete(request)
    return None
