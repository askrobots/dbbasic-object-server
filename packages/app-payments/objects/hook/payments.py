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
reach BEFORE_WRITE: who may do what is a question about a person, and they
are not one. They do meet the ceiling, below.

**The ceiling is decided where the payment lands: LOCKED_CHECK.** A hook
runs before the write lock, so BEFORE_WRITE's ceiling is a friendly early
answer and nothing more: two payments submitted at once each read a ledger
without the other; a payment written below the hook was never asked; an
invoice line cut while a payment was in flight was not seen. The schema
declares LOCKED_CHECK (payments.json `locked_checks`), and object_records
calls it for every create, every change of amount, invoice or status, and
every delete -- whoever the writer -- holding the "ledger" check lock, which
every write to payments, refunds, invoices, invoice_lines and app_settings
takes. So the ledger it sums is the ledger the payment lands on, and the
invoice it measures is the invoice as it is at that instant. It holds the
same invariants BEFORE_WRITE does, minus the ones about who is asking:

- a received payment that adds to an invoice (a create, a raised amount, a
  move to another invoice, a status back to received) must fit under the
  ceiling, computed exactly as above;
- an amount lowered may not go below what has been refunded against it;
- a payment with refunds is not moved to another invoice, or deleted.

A refusal is 409 `check_refused` with the same sentence BEFORE_WRITE would
have given. `invoice_seq` (v3's per-invoice sequence, which serialized
hooked writers only) is no longer stamped or constrained; the column stays
so no data is dropped, and a client value is blanked on create.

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


def _rows(collection, field, value, base, *, indexed=False):
    """The rows of `collection` whose `field` is `value`, read through
    object_records (so a read that fails raises). `indexed` -- LOCKED_CHECK
    asks for it, because it runs inside the write lock where every writer
    waits on it -- uses read_collection_records_where, the same rows
    without copying every other one."""
    reader = getattr(object_records, "read_collection_records_where", None) if indexed else None
    if reader is not None:
        return reader(collection, field, str(value), base_dir=base)
    return [row for row in object_records.read_collection_records(collection, base_dir=base)
            if row.get(field) == value]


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


def _invoice_ceiling(invoice, base, *, indexed=False):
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
        lines = _rows("invoice_lines", "invoice_id", invoice_id, base, indexed=indexed)
    except object_collections.CollectionNotFoundError:
        lines = []                 # no line collection installed: no lines exist
    except Exception:
        return None, _unreadable("Invoice lines")
    if not lines:
        return stamped, None

    folded = object_lines.totals(lines)
    evidence = folded["subtotal_cents"] + max(folded["tax_cents"], document_tax)
    return min(stamped, evidence), None


def _refunds_of(payment_id, base, *, indexed=False):
    """(how many refunds point at one payment, their cents, None) or
    (None, None, refusal)."""
    try:
        rows = _rows("refunds", "payment_id", payment_id, base, indexed=indexed)
    except object_collections.CollectionNotFoundError:
        return 0, 0, None
    except Exception:
        return None, None, _unreadable("Refunds")
    count = total = 0
    for row in rows:
        count += 1
        try:
            total += _cents(row.get("amount_cents"))
        except ValueError:
            return None, None, {
                "error": (f"Refund {row.get('id')} has an unreadable amount; "
                          "correct it before changing the payment it refunds."),
                "status": 409}
    return count, total, None




def _over_ceiling(invoice_id, amount, base, *, exclude_id="", missing_is_refusal=False,
                  indexed=False):
    """A refusal when `amount` more on this invoice would pass its ceiling,
    else None. A missing invoice is None from BEFORE_WRITE (relation
    validation owns it) and a refusal from LOCKED_CHECK, which runs after
    relation validation and so is looking at an invoice deleted since."""
    try:
        invoice = object_records.get_collection_record("invoices", invoice_id, base_dir=base)
    except _MISSING:
        if missing_is_refusal:
            return {"error": (f"Invoice {invoice_id} no longer exists, so nothing says what "
                              "this payment may be. Nothing was recorded."), "status": 409}
        return None
    except Exception:
        return _unreadable("The invoice")

    ceiling, refusal = _invoice_ceiling(invoice, base, indexed=indexed)
    if refusal:
        return refusal

    try:
        payments = _rows("payments", "invoice_id", invoice_id, base, indexed=indexed)
    except Exception:
        return _unreadable("Payments")
    received = 0
    for row in payments:
        if exclude_id and row.get("id") == exclude_id:
            continue
        if (row.get("status") or "received") != "received":
            continue
        try:
            received += _cents(row.get("amount_cents"))
        except ValueError:
            # Skipping it would under-count what has been received and
            # widen the headroom: the open direction.
            return {"error": (f"Payment {row.get('id')} on invoice {invoice_id} has an "
                              "unreadable amount; correct it before recording more."),
                    "status": 409}

    try:
        refunds = _rows("refunds", "invoice_id", invoice_id, base, indexed=indexed)
    except object_collections.CollectionNotFoundError:
        refunds = []
    except Exception:
        return _unreadable("Refunds")
    refunded = 0
    for row in refunds:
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
        }
    return None


def _unnumbered(record):
    """v3 stamped a sequence number here; nothing does now (LOCKED_CHECK
    serializes every writer). A client's number is still blanked, so the
    column never carries a value that looks meaningful and is not."""
    if not _stored(record.get(SEQ)):
        return None
    blanked = dict(record)
    blanked[SEQ] = ""
    return {"record": blanked}


def _ceiling_applies(record):
    return ((record.get("status") or "received") == "received"
            and bool(record.get("invoice_id"))
            and _setting("payments.overpayment_policy", "reject") != "allow")


def _check_create(request):
    record = request.get("record") or {}

    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        return None  # schema validation reports the type error properly
    if amount <= 0:
        return {"error": "Payment amount must be a positive number of cents.", "status": 400}

    if not _ceiling_applies(record):  # required + relation validation own a blank invoice
        return _unnumbered(record)

    refusal = _over_ceiling(record.get("invoice_id"), amount, _base_dir())
    if refusal:
        return refusal
    return _unnumbered(record)


def _changed(record, existing, names):
    return sorted(name for name in names
                  if name != "id" and _stored(record.get(name)) != _stored(existing.get(name)))


def _check_update(request):
    existing = request.get("existing") or {}
    record = request.get("record") or {}
    changes = request.get("changes") or {}
    payment_id = _text(existing.get("id") or record.get("id"))

    # A change is a submitted field whose value would differ: a form posts
    # everything it shows, and sending the amount back unchanged edits
    # nothing.
    changed = _changed(record, existing, changes)
    if not changed:
        return None

    if SEQ in changed and _is_admin(request):
        return {"error": (f"{SEQ} is a retired server-stamped column; it is not edited."),
                "status": 409}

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

    if not _ceiling_applies(record):
        return None
    return _over_ceiling(record.get("invoice_id"), amount, base, exclude_id=payment_id)


def _check_delete(request):
    existing = request.get("existing") or {}
    payment_id = _text(existing.get("id"))
    if not _is_admin(request):
        return {"error": ("A recorded payment is not deleted: money moves, it does not "
                          "mutate. Record a refund, or mark the payment bounced."),
                "status": 409}
    return _refunds_block_delete(payment_id, _base_dir())


def _refunds_block_delete(payment_id, base, *, indexed=False):
    refunds, refunded, refusal = _refunds_of(payment_id, base, indexed=indexed)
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


def LOCKED_CHECK(request):
    """The ledger invariants, decided by object_records inside the write
    lock and the "ledger" check lock, for every writer (see the module
    docstring and payments.json `locked_checks`). Reads only; never asks
    who is writing -- these are facts about money, not permissions.

    `record` is the row as it would be stored, `existing` the row on file
    (read under the lock; None on create). Returns None or a refusal."""
    action = request.get("action")
    record = request.get("record") or {}
    existing = request.get("existing") or {}
    base = request.get("base_dir") or _base_dir()
    payment_id = _text(record.get("id") or existing.get("id"))

    if action == "delete":
        return _refunds_block_delete(payment_id, base, indexed=True)

    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return {"error": "Payment amount must be a positive number of cents.", "status": 409}

    if action == "update":
        changed = set(_changed(record, existing, ("amount_cents", "invoice_id", "status")))
        if not changed:
            return None
        if "amount_cents" in changed or "invoice_id" in changed:
            refunds, refunded, refusal = _refunds_of(payment_id, base, indexed=True)
            if refusal:
                return refusal
            if "amount_cents" in changed and amount < refunded:
                return {"error": (f"Payment {payment_id} has {refunded} cents refunded against "
                                  f"it and cannot be lowered to {amount}."), "status": 409}
            if "invoice_id" in changed and refunds:
                return {"error": (f"Payment {payment_id} has refunds, and each is stamped with "
                                  "the invoice it was refunded on. Delete the refunds before "
                                  "moving the payment to another invoice."), "status": 409}
        # Only what ADDS to an invoice can pass its ceiling: a lowered
        # amount or a bounce never can, and is never refused for it.
        try:
            before = int(existing.get("amount_cents") or 0)
        except (TypeError, ValueError):
            before = 0
        was_received = (existing.get("status") or "received") == "received"
        adds = ("invoice_id" in changed or not was_received or amount > before)
        if not adds:
            return None

    if not _ceiling_applies(record):
        return None
    return _over_ceiling(record.get("invoice_id"), amount, base, exclude_id=payment_id,
                         missing_is_refusal=True, indexed=True)
