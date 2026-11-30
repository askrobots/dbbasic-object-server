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
  headroom). That is the permission rules now (no delete grant, the owner
  fallback denied), not code here.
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

**The headroom is decided where the refund lands: LOCKED_CHECK.** A hook
runs before the write lock, so BEFORE_WRITE's gate is a friendly early
answer: two refunds submitted at once each read a ledger without the
other, a refund written below the hook was never asked, and a payment
bounced or lowered while a refund was in flight was not seen. The schema
declares LOCKED_CHECK (refunds.json `locked_checks`), which object_records
calls for every create and every change of amount, payment or invoice --
whoever the writer, the two actions included -- holding the "ledger" check
lock every write to payments also takes. It holds the gate's invariants
against the ledger as it is when the refund lands:

- the payment exists and has not bounced, and the refund fits in what is
  left of it after the OTHER refunds (checked when a write adds: a create,
  a raised amount, a move to another payment);
- invoice_id is the payment's invoice -- a storage-level writer that did
  not ask this hook to stamp it is refused, not corrected.

A refusal is 409 `check_refused` with the same sentence the gate gives.
Deleting a refund is not checked: it only gives headroom back (only an
admin may, by the permission rules). `payment_seq` (v3's per-payment sequence,
which serialized hooked writers only) is no longer stamped or constrained;
the column stays so no data is dropped, and a client value is blanked.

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
    return {"error": (f"{what} could not be read, so this refund cannot be checked "
                      "against what has already been refunded. Nothing was changed."),
            "status": 503}


def _gate(record, base, *, exclude_id="", missing_is_refusal=False, indexed=False):
    """The create gate, run over the row as it would be stored. Returns
    (refusal, None), or (None, the payment's invoice_id). (None, None) when
    there is nothing to gate (schema validation will report why) -- unless
    `missing_is_refusal`, which LOCKED_CHECK asks for: it runs after
    validation, so a payment missing then was deleted since."""
    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        amount = 0 if missing_is_refusal else None
        if amount is None:
            return None, None  # schema validation reports the type error properly
    # A positive amount is the schema's validation.min, for every writer.

    payment_id = record.get("payment_id")
    if not payment_id:
        if missing_is_refusal:
            return {"error": "A refund names the payment it refunds.", "status": 409}, None
        return None, None  # required + relation validation own this
    try:
        payment = object_records.get_collection_record("payments", payment_id, base_dir=base)
    except _MISSING:
        if missing_is_refusal:
            return {"error": (f"Payment {payment_id} no longer exists, so there is nothing to "
                              "refund. Nothing was recorded."), "status": 409}, None
        return None, None  # relation validation owns a missing payment
    except Exception:
        return _unreadable("The payment"), None
    if (payment.get("status") or "received") == "bounced":
        return {"error": "Cannot refund a bounced payment.", "status": 409}, None

    try:
        refunds = _rows("refunds", "payment_id", payment_id, base, indexed=indexed)
    except Exception:
        return _unreadable("Refunds"), None
    prior = 0
    for row in refunds:
        if exclude_id and row.get("id") == exclude_id:
            continue
        try:
            prior += int(row.get("amount_cents") or 0)
        except (TypeError, ValueError):
            # Skipping it would under-count what has gone back and widen
            # the headroom: the open direction.
            return {"error": (f"Refund {row.get('id')} on payment {payment_id} has an "
                              "unreadable amount; correct it before refunding more."),
                    "status": 409}, None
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
        }, None
    return None, _stored(payment.get("invoice_id"))


def _check_create(request):
    record = dict(request.get("record") or {})
    refusal, invoice_id = _gate(record, _base_dir())
    if refusal:
        return refusal
    if invoice_id is None:
        if not _stored(record.get(SEQ)):
            return None
        record[SEQ] = ""  # carry no number, never the client's
        return {"record": record}
    # Stamp: invoice_id always comes from the payment, never the client.
    # (v3 also stamped a sequence number here; the column is retired and
    # a client's value is blanked.)
    record["invoice_id"] = invoice_id
    record[SEQ] = ""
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
        return {"error": f"{SEQ} is a retired server-stamped column; it is not edited.",
                "status": 409}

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

    refusal, invoice_id = _gate(record, _base_dir(), exclude_id=_stored(existing.get("id")))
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
    if _stored(record.get("invoice_id")) == invoice_id:
        return None
    # The payment changed, or a stored row's invoice disagrees with its
    # payment (written before the gate checked it): carry the payment's.
    record["invoice_id"] = invoice_id
    return {"record": record}


def BEFORE_WRITE(request):
    action = request.get("action")
    if action == "create":
        return _check_create(request)
    if action == "update":
        return _check_update(request)
    return None


def LOCKED_CHECK(request):
    """The refund invariants, decided by object_records inside the write
    lock and the "ledger" check lock, for every writer (see the module
    docstring and refunds.json `locked_checks`). Reads only; never asks
    who is writing.

    `record` is the row as it would be stored, `existing` the row on file
    (read under the lock; None on create). Returns None or a refusal."""
    action = request.get("action")
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}
    existing = request.get("existing") or {}
    base = request.get("base_dir") or _base_dir()

    adds = True
    if action == "update":
        try:
            raised = int(record.get("amount_cents") or 0) > int(existing.get("amount_cents") or 0)
        except (TypeError, ValueError):
            raised = True
        adds = raised or _stored(record.get("payment_id")) != _stored(existing.get("payment_id"))

    if adds:
        refusal, invoice_id = _gate(record, base, exclude_id=_stored(existing.get("id")),
                                    missing_is_refusal=True, indexed=True)
        if refusal:
            return refusal
    else:
        # A refund lowered, or its invoice touched, takes no headroom; what
        # still has to hold is that it names its payment's invoice.
        try:
            payment = object_records.get_collection_record(
                "payments", _stored(record.get("payment_id")), base_dir=base)
        except _MISSING:
            return {"error": (f"Payment {record.get('payment_id')} no longer exists. Nothing "
                              "was changed."), "status": 409}
        except Exception:
            return _unreadable("The payment")
        invoice_id = _stored(payment.get("invoice_id"))

    if _stored(record.get("invoice_id")) != invoice_id:
        return {"error": (f"A refund's invoice is its payment's invoice ({invoice_id or 'none'}), "
                          f"not {_stored(record.get('invoice_id')) or 'blank'}. Nothing was "
                          "recorded."), "status": 409}
    return (_line_ceiling(action, record, existing, invoice_id, base)
            or _goodwill_ceiling(record, existing, base)
            or _credit_note_ceiling(record, existing, invoice_id, base))


def _credit_note_ceiling(record, existing, invoice_id, base):
    """A refund that returns the money a credit note cancelled (refunds v7,
    credit_note_id: refunding a sale is a credit note plus a refund, the
    owner's decision of 2026-11-30) cites a credit note that credits this
    refund's invoice and is not void, and the refunds citing it never add up
    to more than the credit note is worth."""
    credit_note_id = _stored(record.get("credit_note_id")).strip()
    if not credit_note_id:
        return None
    import object_collections
    try:
        try:
            note = object_records.get_collection_record("invoices", credit_note_id, base_dir=base)
        except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError):
            note = None
        given = sum(int(_stored(r.get("amount_cents")) or 0)
                    for r in object_records.read_collection_records("refunds", base_dir=base)
                    if _stored(r.get("credit_note_id")) == credit_note_id
                    and _stored(r.get("id")) != _stored(existing.get("id")))
    except object_collections.CollectionNotFoundError:
        note, given = None, 0
    except Exception:
        return _unreadable("The credit note this refund returns money for")
    if (note is None or _stored(note.get("doc_type")) != "credit_note"
            or _stored(note.get("status")) == "void"):
        return {"error": f"Credit note {credit_note_id} does not exist. Nothing was recorded.",
                "status": 409}
    if _stored(note.get("credits_invoice_id")) != invoice_id:
        return {"error": (f"Credit note {credit_note_id} credits another invoice, not "
                          f"{invoice_id or 'none'}. Nothing was recorded."), "status": 409}
    value = int(_stored(note.get("total_cents")) or 0)
    if given + int(_stored(record.get("amount_cents")) or 0) > value:
        return {"error": (f"Credit note {credit_note_id} is worth {value}; {given} has already "
                          f"been refunded against it. Nothing was recorded."), "status": 409}
    return None


def _goodwill_ceiling(record, existing, base):
    """A refund that pays out goodwill (refunds.goodwill_id, app-counter)
    cites a goodwill record that exists, and the refunds citing it never
    add up to more than the value a manager approved."""
    goodwill_id = _stored(record.get("goodwill_id")).strip()
    if not goodwill_id:
        return None
    import object_collections
    try:
        try:
            granted = object_records.get_collection_record("goodwill", goodwill_id, base_dir=base)
        except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
            granted = None
        given = sum(int(_stored(r.get("amount_cents")) or 0)
                    for r in object_records.read_collection_records("refunds", base_dir=base)
                    if _stored(r.get("goodwill_id")) == goodwill_id
                    and _stored(r.get("id")) != _stored(existing.get("id")))
    except Exception:
        return _unreadable("The goodwill this refund pays out")
    if granted is None:
        return {"error": f"Goodwill {goodwill_id} does not exist. Nothing was recorded.",
                "status": 409}
    value = int(_stored(granted.get("value_cents")) or 0)
    if given + int(_stored(record.get("amount_cents")) or 0) > value:
        return {"error": (f"That goodwill was approved for {value}; {given} has already been paid "
                          f"out against it. Nothing was recorded."), "status": 409}
    return None


def _line_ceiling(action, record, existing, invoice_id, base):
    """A refund that cites an order line (refunds v6, the Corner Cup
    finding: refunds carried no line, only reason text) must cite a line
    of the order its invoice bills, and with the refunds and credit notes
    already citing that line must not correct more than was sold. Decided
    here, inside the ledger lock, so two cashiers refunding the same soup
    at once cannot both give it back."""
    line_id = _stored(record.get("order_line_id")).strip()
    if not line_id:
        return None
    if action == "update" and line_id == _stored(existing.get("order_line_id")).strip() \
            and _stored(record.get("quantity")) == _stored(existing.get("quantity")):
        return None
    import object_collections
    import object_corrections

    def rows(collection):
        try:
            return object_records.read_collection_records(collection, base_dir=base)
        except object_collections.CollectionNotFoundError:
            return []

    try:
        line = next((row for row in rows("order_lines") if _stored(row.get("id")) == line_id), None)
        invoices = rows("invoices")
        invoice = next((row for row in invoices if _stored(row.get("id")) == invoice_id), None)
        order = next((row for row in rows("orders")
                      if line and _stored(row.get("id")) == _stored(line.get("order_id"))), None)
        already = object_corrections.corrected_quantity(
            line_id, refunds=rows("refunds"), invoices=invoices,
            invoice_lines=rows("invoice_lines"), exclude_refund_id=_stored(existing.get("id")))
    except Exception:
        return _unreadable("The order line this refund cites")
    if line is None:
        return {"error": f"Order line {line_id} does not exist. Nothing was recorded.",
                "status": 409}
    bills = {_stored(b.get("id")) for b in object_corrections.bills_for_order(order, [invoice] if invoice else [])}
    if invoice_id not in bills:
        return {"error": (f"Order line {line_id} is not on the order invoice {invoice_id or 'none'} "
                          f"bills, so this refund cannot cite it. Nothing was recorded."),
                "status": 409}
    if _stored(record.get("credit_note_id")).strip():
        # The credit note this refund pays out already counted these units
        # against the line (its own line cites it); counting the refund too
        # would give back one soup and call it two. _credit_note_ceiling
        # caps the money at the credit note's value.
        return None
    refusal = object_corrections.ceiling_refusal(line, record.get("quantity"), already)
    if refusal:
        return {"error": refusal + " Nothing was recorded.", "status": 409}
    return None
