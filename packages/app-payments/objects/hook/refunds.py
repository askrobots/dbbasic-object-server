"""Pre-write hook for refunds: the invariant gate, the stamp, and a refund
that stays what it was when it was recorded.

Two doctrines in one hook (docs/logic-decisions.md):
- #3 money moves: a refund is a compensating record; this gate keeps the
  movement honest -- amount <= payment.amount minus prior refunds, and no
  refunding a bounced payment. Sums refund records directly (authoritative,
  never derived values).
- #1 stamp point-in-time facts: invoice_id is copied from the payment at
  write time (a transform), never trusted from the client -- so invoices can
  roll refunds up directly and the pointer can never disagree with the
  payment it compensates.

Both used to hold on CREATE only, while the owner could PUT and DELETE. A
4000 refund was raised to 25000 on a 10000 payment; a 100 refund was
edited to -999999, which the invoice rollup read as 999999 more paid; a
refund was re-pointed at an invoice that was never paid; a full refund
was deleted and issued again, so 20000 went out against 10000 with one
record on file. A compensating record that can itself be rewritten
compensates for nothing, so:

- Somebody who is not an admin may change only `reason`. The amount, the
  payment, the invoice and the date are the record of money that left.
  The correction for a refund that should not have been made is a new
  payment; for one that was too small, another refund.
- Nobody but an admin may delete a refund (deleting one reopens its
  headroom).
- An admin may do both, through the same gate as a create: positive
  amount, within the payment minus the OTHER refunds, not against a
  bounced payment, and invoice_id is whatever the payment says -- an
  invoice_id that disagrees with the payment is refused, not corrected
  silently.

This position is the conservative one, taken because the owner had not
decided otherwise. Loosening it is one edit to _OWNER_EDITABLE.

action_disposition_return and action_resolve_dispute write refunds at the
storage level and ask this hook first, by calling it with action "create"
and writing the record it hands back.

**Two refunds at once.** A hook runs before the write lock, so by itself
the headroom check is advisory: two refunds of 6000 against a 10000
payment, submitted at the same instant, each read the ledger without the
other and both passed. What closes that is `payment_seq` plus the
schema's unique constraint on it per payment, which object_records checks
INSIDE the lock:

- On the read that sums the prior refunds, the hook also takes the
  highest payment_seq among them, and stamps the new refund with the next
  one.
- If another refund of the payment landed after that read, it took that
  number, and this write is refused (409 unique_violation) instead of
  landing on headroom that is no longer there.
- So a refund that lands was checked against exactly the sequenced
  refunds on file when it landed: numbers are handed out in order with no
  gaps, a number is free only to a writer whose read saw every earlier
  one, and nothing landed between that read and the write or the number
  would be gone.

This holds for the two actions as well as for HTTP, because they write
the record this hook hands back, number included; what they must do is
treat object_records.UniqueConstraintError on that write as "somebody
else refunded this payment just now -- ask again".

What it does not cover: a refund written at the storage level WITHOUT
asking this hook (none ships; it would carry no number); an admin's edit
of an amount, which is re-checked but not re-sequenced; an admin deleting
or re-pointing a numbered refund, which frees its number for a write
already in flight to take without having seen everything; and the payment
being bounced underneath. The field is
server-owned in effect: a client's value is always overwritten on
create, and nobody may edit it.

Every read fails CLOSED: a collection that cannot be read is a 503, never
"nothing there".
"""

import os

import object_collections
import object_records

SEQ = "payment_seq"

# What the person who recorded a refund may still change. An allow-list,
# so a field added to the schema later is frozen until somebody decides
# otherwise.
_OWNER_EDITABLE = {"reason"}

_MISSING = (object_records.RecordNotFoundError,
            object_collections.CollectionNotFoundError,
            object_records.InvalidRecordIdError)


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _stored(value):
    return "" if value is None else str(value)


def _is_admin(request):
    roles = (request.get("subject") or {}).get("roles") or []
    return "admin" in roles


def _unreadable(what):
    return {"error": (f"{what} could not be read, so this refund cannot be checked "
                      "against what has already been refunded. Nothing was changed."),
            "status": 503}


def _gate(record, base, *, exclude_id=""):
    """The create gate, run over the row as it would be stored. Returns
    (refusal, None, None), or (None, the payment's invoice_id, the next
    payment_seq) -- the number taken from the SAME read of refunds the sum
    was, which is the whole point of it. (None, None, None) when there is
    nothing to gate (schema validation will report why)."""
    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        return None, None, None  # schema validation reports the type error properly
    if amount <= 0:
        return ({"error": "Refund amount must be a positive number of cents.", "status": 400},
                None, None)

    payment_id = record.get("payment_id")
    if not payment_id:
        return None, None, None  # required + relation validation own this
    try:
        payment = object_records.get_collection_record("payments", payment_id, base_dir=base)
    except _MISSING:
        return None, None, None  # relation validation owns a missing payment
    except Exception:
        return _unreadable("The payment"), None, None
    if (payment.get("status") or "received") == "bounced":
        return {"error": "Cannot refund a bounced payment.", "status": 409}, None, None

    try:
        refunds = object_records.read_collection_records("refunds", base_dir=base)
    except Exception:
        return _unreadable("Refunds"), None, None
    prior = 0
    highest = 0
    for row in refunds:
        if row.get("payment_id") != payment_id or (exclude_id and row.get("id") == exclude_id):
            continue
        try:
            highest = max(highest, int(str(row.get(SEQ) or "").strip() or 0))
        except ValueError:
            pass  # a legacy or hand-edited row with no usable number
        try:
            prior += int(row.get("amount_cents") or 0)
        except (TypeError, ValueError):
            # Skipping it would under-count what has gone back and widen
            # the headroom: the open direction.
            return {"error": (f"Refund {row.get('id')} on payment {payment_id} has an "
                              "unreadable amount; correct it before refunding more."),
                    "status": 409}, None, None
    try:
        paid = int(payment.get("amount_cents") or 0)
    except (TypeError, ValueError):
        paid = 0  # nothing readable was paid: nothing is refundable
    refundable = paid - prior
    if amount > refundable:
        return {
            "error": (
                f"Refund of {amount} cents exceeds the refundable "
                f"{max(refundable, 0)} cents on payment {payment_id} "
                f"({paid} paid, {prior} already refunded)."
            ),
            "status": 409,
        }, None, None
    return None, _stored(payment.get("invoice_id")), highest + 1


def _check_create(request):
    record = dict(request.get("record") or {})
    refusal, invoice_id, number = _gate(record, _base_dir())
    if refusal:
        return refusal
    if invoice_id is None:
        if not _stored(record.get(SEQ)):
            return None
        record[SEQ] = ""  # nothing was checked: carry no number, never the client's
        return {"record": record}
    # Stamp: invoice_id always comes from the payment, never the client --
    # and the sequence number this refund's headroom was checked at.
    record["invoice_id"] = invoice_id
    record[SEQ] = str(number)
    return {"record": record}


def _check_update(request):
    existing = request.get("existing") or {}
    record = dict(request.get("record") or {})
    changes = request.get("changes") or {}

    # A change is a submitted field whose value would differ: a form posts
    # everything it shows, and sending the amount back unchanged edits
    # nothing.
    changed = sorted(name for name in changes
                     if name != "id" and _stored(record.get(name)) != _stored(existing.get(name)))
    if not changed:
        return None

    if SEQ in changed and _is_admin(request):
        return {"error": (f"{SEQ} is the order refunds landed on their payment. The "
                          "server stamps it; it is not edited."), "status": 409}

    if not _is_admin(request):
        frozen = [name for name in changed if name not in _OWNER_EDITABLE]
        if frozen:
            return {"error": (
                f"A recorded refund is not edited ({', '.join(frozen)}): money moves, "
                "it does not mutate. If too little was refunded, record another refund; "
                "if this one should not have been made, record the payment again."),
                "status": 409}
        return None

    if not {"amount_cents", "payment_id", "invoice_id"} & set(changed):
        return None

    refusal, invoice_id, number = _gate(record, _base_dir(),
                                        exclude_id=_stored(existing.get("id")))
    if refusal:
        return refusal
    if invoice_id is None:
        return None
    if _stored(record.get("invoice_id")) != invoice_id and "invoice_id" in changed:
        return {"error": (f"A refund's invoice is its payment's invoice "
                          f"({invoice_id or 'none'}); it cannot be set to "
                          f"{_stored(record.get('invoice_id')) or 'blank'}. "
                          "Re-point the refund at another payment instead."),
                "status": 409}
    if "payment_id" not in changed:
        if _stored(record.get("invoice_id")) == invoice_id:
            return None
        # A stored row whose invoice disagrees with its payment (written
        # before the gate checked it): carry the payment's invoice, keep
        # the number -- the refund stays on the payment it was numbered on.
        record["invoice_id"] = invoice_id
        return {"record": record}
    # The payment changed: carry its invoice, and take the next number on
    # the payment it joins, as a create would. Its old number belongs to
    # the payment it left and could collide here.
    record["invoice_id"] = invoice_id
    record[SEQ] = str(number)
    return {"record": record}


def _check_delete(request):
    if not _is_admin(request):
        return {"error": ("A recorded refund is not deleted: money moves, it does not "
                          "mutate. If it should not have been made, record the payment "
                          "again."), "status": 409}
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
