"""webhook_stripe -- Stripe's word arrives, verified, and becomes a payment.

Served by the core raw-body endpoint (POST /webhooks/stripe): this object
receives the exact bytes on the wire plus the stripe-signature header,
verifies the HMAC (object_stripe -- constant-time, replay-windowed, fails
closed on anything malformed), and only then lets the event mean anything.

What it does with a verified event is deliberately tiny: **write the
payment record, nothing else.** checkout.session.completed with an
invoice_id in metadata becomes one payments row -- owner stamped from the
invoice, reference carrying the Stripe ids, deduped against the event id
so Stripe's at-least-once delivery (they redeliver for days on non-2xx)
can never double-record money. Everything downstream -- the invoice
flipping paid, the books journal, the receipt -- is the SAME reaction
chain any payment triggers. The predecessor's Stripe silo happened
because webhook code did bespoke things; here the webhook is just another
door into the one pipeline.

Storage-level writes do not reach the synchronous dispatcher, so this is
the third instance of docs/logic-decisions.md #9 -- and per that entry,
the third instance buys the real fix rather than a third workaround: the
change-dispatch daemon pass (DBBASIC_ENABLE_CHANGE_DISPATCH=true) replays
reactions from the change log. Deploying Stripe means enabling it; the
daemon's boot line says whether it is on.

Response discipline: 2xx for handled AND deliberately-ignored events
(a 4xx makes Stripe hammer retries for days); 400 only for signature
failures, where retrying can never help; nothing about the input is ever
reflected back.

Three things are checked before money is recorded, each learned from a
way the first version could be wrong about it:

- **"Could not check" is not "duplicate".** When payments cannot be read
  the dedup check cannot run, and acknowledging the event then (it used
  to answer 200 "duplicate") makes Stripe stop redelivering a payment
  that was never recorded. That case answers 503, so Stripe redelivers
  and the retry is still safe because of the dedup.
- **Completed is not paid.** checkout.session.completed arrives with
  payment_status "unpaid" for delayed methods (bank debits, vouchers);
  the money, if it ever comes, is announced by
  checkout.session.async_payment_succeeded, which is handled here too.
  Only payment_status "paid" records a received payment; anything else is
  acknowledged and recorded nowhere. A session is recorded at most once
  whichever of its events arrives, because the session id is part of the
  dedup as well as the event id.
- **The amount is in the session's currency.** amount_total is minor
  units of THAT currency; recording 2500 JPY as 2500 cents on a USD
  invoice books the wrong money. A session whose currency differs from the
  invoice's is acknowledged, recorded nowhere, and says so in the response
  (needs_attention) -- real money arrived and a person must reconcile it.

And one is checked by the record layer itself, as for every other writer:
the payment may not take its invoice past what it is worth at the moment
it lands (payments.json `locked_checks`; two checkout sessions paid for one
balance, or an invoice lowered after its session was made). A refusal is
answered 409 with needs_attention and is NOT acknowledged: real money
arrived, so Stripe keeps redelivering (and shows the endpoint failing)
until a person refunds the excess or makes room on the invoice, and the
redelivery is then recorded normally. Whether such money should instead
be booked as a customer credit is the owner's decision (the
payments.overpayment_policy=allow setting already does that, for every
writer). A check that could not decide is 503: redeliver.
"""

import json
import os
from datetime import datetime, timezone

import object_ids
import object_records
import object_stripe

ACTOR = "webhook_stripe"

HANDLED_EVENTS = {"checkout.session.completed",
                  "checkout.session.async_payment_succeeded"}

_UNREADABLE = object()

# The ledger's locked check (payments.json `locked_checks`) refuses a payment
# that would take its invoice past what it is worth, for this writer as for
# every other. getattr: a platform without locked checks raises nothing here.
_CHECK_REFUSED = getattr(object_records, "CheckRefusedError", ())


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _already_recorded(base, *ids):
    """Stripe delivers at-least-once for days; the event id (and the
    session id) are the dedup keys, carried as whole tokens in the
    payment's reference field. Returns True/False, or _UNREADABLE when
    payments could not be read -- which is NOT an answer: the caller must
    neither record (it might be a duplicate) nor acknowledge (Stripe would
    stop redelivering a payment nobody recorded)."""
    wanted = {i for i in ids if i}
    try:
        rows = object_records.read_collection_records("payments", base_dir=base)
    except Exception:
        return _UNREADABLE
    for row in rows:
        if wanted & set(str(row.get("reference") or "").split()):
            return True
    return False


def POST(request):
    config = object_stripe.stripe_config_from_env()
    if not config.configured:
        # Unconfigured means this endpoint should not exist yet; give the
        # prober nothing to learn.
        return {"status": 404, "error": "Unknown webhook"}

    raw = request.get("_raw_body")
    headers = request.get("_headers") or {}
    signature = headers.get("stripe-signature") or headers.get("Stripe-Signature") or ""
    if not isinstance(raw, str) or not raw:
        return {"status": 400, "error": "Missing body"}

    verdict = object_stripe.verify_webhook_signature(
        raw.encode("utf-8"), signature, config.webhook_secret)
    if not verdict.get("ok"):
        # Retrying an invalid signature can never help, so 400 is honest --
        # and the reason goes to our log, not to the caller.
        return {"status": 400, "error": "Signature verification failed"}

    try:
        event = object_stripe.parse_event(raw.encode("utf-8"))
    except Exception:
        return {"status": 400, "error": "Unparseable event"}

    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    if not event_id:
        return {"status": 400, "error": "Event carries no id"}
    if event_type not in HANDLED_EVENTS:
        # Acknowledged and deliberately ignored: a 4xx here would make
        # Stripe redeliver an event we will never want, for days.
        return {"status": 200, "ok": True, "ignored": event_type}

    base = _base_dir()
    session = (event.get("data") or {}).get("object") or {}
    session_id = str(session.get("id") or "")
    recorded = _already_recorded(base, event_id, session_id)
    if recorded is _UNREADABLE:
        # Not a duplicate and not handled: make Stripe redeliver.
        return {"status": 503, "error": "Could not check for a duplicate; "
                                        "redeliver"}
    if recorded:
        return {"status": 200, "ok": True, "duplicate": event_id}

    metadata = session.get("metadata") or {}
    invoice_id = str(metadata.get("invoice_id") or "").strip()
    amount_total = session.get("amount_total")
    if not invoice_id or not isinstance(amount_total, int) or amount_total <= 0:
        # A completed session this server did not mint (no invoice_id) is
        # acknowledged but recorded nowhere -- we only book what we asked
        # to be paid.
        return {"status": 200, "ok": True, "ignored": "no invoice metadata"}

    payment_status = str(session.get("payment_status") or "")
    if payment_status != "paid":
        # Delayed methods complete the session before the money moves;
        # async_payment_succeeded announces it if it ever does.
        return {"status": 200, "ok": True,
                "ignored": f"payment_status {payment_status or 'missing'}: "
                           "no money received yet"}

    try:
        invoice = object_records.get_collection_record("invoices", invoice_id, base_dir=base)
    except Exception:
        return {"status": 200, "ok": True, "ignored": f"invoice gone: {invoice_id}"}

    session_currency = str(session.get("currency") or "").strip().upper()
    invoice_currency = str(invoice.get("currency") or "").strip().upper()
    if not session_currency or session_currency != invoice_currency:
        # Acknowledged (a retry can never fix this) and recorded nowhere:
        # booking these minor units as the invoice's would be the wrong
        # amount of money. Real money did arrive, so say so.
        return {"status": 200, "ok": True,
                "ignored": "currency mismatch: not recorded",
                "needs_attention": (f"Stripe session {session_id} paid "
                                    f"{amount_total} in {session_currency or 'an unstated currency'} "
                                    f"for invoice {invoice_id} in "
                                    f"{invoice_currency or 'an unstated currency'}; "
                                    "reconcile it by hand")}

    created = event.get("created")
    received_on = (datetime.fromtimestamp(created, tz=timezone.utc).date().isoformat()
                   if isinstance(created, int) else
                   datetime.now(timezone.utc).date().isoformat())
    payment_id = object_ids.new_uuid4()
    try:
        object_records.create_collection_record(
            "payments",
            {
                "id": payment_id,
                "invoice_id": invoice_id,
                "amount_cents": str(amount_total),
                # "card", not "stripe": the enum names the INSTRUMENT the
                # customer used, which is what a bookkeeper reconciles by --
                # the provider's identity already rides in `reference` and
                # would be a second, redundant vocabulary here. The schema
                # caught this: an enum earning its keep.
                "method": "card",
                "received_on": received_on,
                # Both ids: the event id is the dedup key, the session id is
                # what a human pastes into the Stripe dashboard search.
                "reference": f"{event_id} {session_id}".strip(),
                "notes": "Recorded from Stripe checkout webhook",
                "status": "received",
                "owner_id": invoice.get("owner_id", ""),
            },
            base_dir=base, actor=ACTOR)
    except _CHECK_REFUSED as exc:
        if getattr(exc, "code", "") != "check_refused":
            # The ledger check could not decide (a read failed, its lock was
            # busy): 503, redeliver, exactly like a failed write.
            return {"status": 503, "error": "Could not check the payment against the "
                                            "invoice; redeliver"}
        # Over the invoice's ceiling as it stands when the payment would
        # land (two checkouts paid for one balance, or the invoice was
        # lowered after the session was made). Real money arrived, so this
        # is NOT acknowledged: Stripe keeps redelivering and shows the
        # endpoint failing, and a redelivery after a person makes room
        # (a bounce, a raised invoice, payments.overpayment_policy=allow)
        # is recorded normally -- the dedup above makes that safe.
        return {"status": 409, "error": "Payment not recorded: over the invoice's balance",
                "needs_attention": (f"Stripe session {session_id} paid {amount_total} for "
                                    f"invoice {invoice_id}, more than is left to pay on it "
                                    f"({str(exc)[:160]}); refund the excess in Stripe or "
                                    "make room on the invoice, then let Stripe redeliver")}
    except Exception as exc:
        # A 5xx makes Stripe redeliver -- which is exactly right for a
        # transient write failure, and safe because of the dedup above.
        return {"status": 500, "error": f"Could not record payment: {str(exc)[:120]}"}

    return {"status": 200, "ok": True, "payment_id": payment_id,
            "invoice_id": invoice_id, "amount_cents": amount_total}
