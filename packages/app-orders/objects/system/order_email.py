"""system_order_email -- the shop finally says something back.

Until this handler existed a customer paid and heard silence. Every piece
of the machinery was already here -- object_email.enqueue writes a row,
the daemon's process_email_outbox pass drains it -- and nothing in the
whole server ever composed a message to a buyer. This composes four, and
each one is sent by a TRANSITION rather than a button:

  order confirmed -- what they bought, the total, the tracking link, and
      the pay link if the bill is still open
  shipped         -- the carrier and tracking number if the parcel has
      them, and the tracking link
  ready           -- a PICKUP order is made and waiting to be collected
  refunded        -- how much went back, and which order it came off

A button would be a fourth thing somebody has to remember on a busy
Friday, and the whole complaint this slice answers is that the shop was
already forgetting. A transition cannot be forgotten: the fact that
causes the email IS the email's trigger.

**It queues; it never sends.** enqueue() is a plain local write of one
`queued` row. Nothing here opens a socket. A slow SMTP server would
otherwise add its timeout to the write that triggered it -- an order
confirmation would make taking the money slower, and a broken relay would
make it fail. The daemon owns delivery, retries and backoff, and it
already logs "outbound mail is queuing only" when no transport is
configured. So on a server with no SMTP at all, every message still lands
in the outbox, inspectable, and nothing errors: the shop's voice is
recorded even where it cannot yet be heard.

Placement is doctrine #6: a REACTION, post-commit, best-effort, never a
gate. It cannot fail the write that confirmed the order or recorded the
refund. Every failure lands in the result rather than an exception.

**Idempotency by provenance (#7), on the OUTBOX ROW.** The change
dispatcher promises at-least-once delivery, so this handler will see the
same order again -- and the confirmed email's trigger is `status is
confirmed`, a state the order SITS in, not an edge it crosses, so every
later write to a confirmed order re-fires it. Each message therefore
carries a marker in its outbox row's source_object_id:

    system_order_email:orders/{order_id}:confirmed
    system_order_email:orders/{order_id}:shipped
    system_order_email:orders/{order_id}:ready
    system_order_email:orders/{order_id}:refunded/{refund_id}

and the handler refuses to compose one whose marker it can already find.

The marker lives on the outbox row rather than on a stamped field on the
order, and the choice is not arbitrary. The outbox row IS the message: the
claim being recorded is "this message exists", and putting that claim
anywhere else means two records that can disagree -- an order stamped
`confirmation_sent` whose message was never actually written is a customer
who will never be told, and nothing will ever notice. It also matches the
house pattern exactly (system_order_fulfillment stamps
`shipments/{id}:line/{id}` into stock_moves.reference and scans for it).
And it is the only option that gets refunds right: a second refund on one
order is a second fact that deserves a second email, so the refund's own
id is part of its marker, while an order-level `refund_email_sent` flag
would silence it. The honest cost: a compaction that discarded delivered
outbox rows would let a replay re-send. Nothing prunes the outbox today
(object_daemon.process_email_outbox only updates rows), and the day
something does, its retention window is the thing to argue about -- which
is a better place for the argument than a stamped boolean nobody can
audit.

**"Your order is ready" is the one of the four that is not a courtesy.**
A confirmation is reassurance and a shipping note is a convenience: in
both cases the customer is at home and can wait. A pickup customer cannot.
Without this message they stand at a counter guessing, or they turn up
twenty minutes early and hover, or they do not turn up at all and the food
goes cold on a shelf -- and the whole promise of ordering ahead is that
you do not have to stand there. That is why it is a TRANSITION and not a
button: on a busy Friday the button is the first thing that gets forgotten,
and the fact that causes the message IS the message's trigger.

It fires only for a PICKUP order. `fulfillment_method` decides -- read
with .get, so a box whose orders schema predates the pickup slice simply
never sends it -- because "ready for collection" is a lie to somebody
whose parcel is going in a van, and there is nowhere for a shipping
customer to come and get it.

**SMS is the honest channel, and it is a CONNECTOR boundary, not an
adapter written here.** A person walking back from the car park reads a
text; they do not check email. So the channel is named in a setting,
`notify.sms_provider`, defaulting to `none`, and it degrades EXACTLY the
way the carrier work degrades: with nothing configured the message still
goes -- by email -- the result says which channel carried it, and nothing
pretends to have sent a text. `manual` means the counter phones them, and
says so. Any other value names a provider that is not installed on this
box, which is reported rather than silently ignored: an operator who
pasted a provider name in and got silence would reasonably conclude the
system was texting people.

What is deliberately NOT written here is a Twilio-shaped adapter. Nothing
in this repo can test one, an untested integration against a paid API is
the worst kind of confident wrong answer, and the second half of the
argument is bigger than the first: orders carries no customer_phone at
all, so even a perfect adapter would have no number to send to. Adding
that column is the pickup slice's business, not this handler's. What an
SMS connector must provide when it exists is one function shaped like
app-shipping's carrier interface -- send(to, text, *, base_dir) answering
in the connector vocabulary ({"ok": True} / {"skip": True, "reason"} /
{"ok": False, "error", "permanent"}) -- and the choice of channel stays
here while the credentials stay over there.

**Degrading honestly.** No customer_email on the order: skipped, with the
reason in the result, never a crash and never a message sent to "". No
portal.base_url configured: the mail goes out with no links rather than
with guaranteed-404 ones, exactly as system_invoice_aging's dunning mail
already does. No shipments collection, no invoices collection: those are
other packages, app-orders depends on neither, and their absence costs a
line of detail rather than the message.

Plain text only. An HTML alternative is supported by the outbox
(html_body) and deliberately unused: these are four short paragraphs a
person reads, every mail client on earth renders text, and a templating
layer is the kind of thing that gets built once and then owns every
future change to a sentence.
"""

import os
import secrets

import object_email
import object_money
import object_records

HANDLES = [
    "orders.record.created",
    "orders.record.updated",
    "refunds.record.created",
]

ACTOR = "system_order_email"

# The confirmation fires anywhere at or past `confirmed`, not only on the
# exact value. The zero-touch shop (app-shop's auto_fulfill) confirms and
# ships a paid order in one burst of writes, so an order can be `shipped`
# by the time this handler first sees it -- and a buyer who never got a
# confirmation because their order moved too fast is exactly the silence
# this slice exists to end. The marker makes the wider net safe.
# The pickup rungs are in the set for the same reason and not by
# accident: `preparing`, `ready` and `collected` are all past `confirmed`,
# and a counter shop that takes an order and starts making it in one burst
# of writes would otherwise never send a confirmation at all.
CONFIRMED_ONWARD = {"confirmed", "processing", "partial", "shipped",
                    "delivered", "preparing", "ready", "collected"}

# Same reasoning for the shipping note: `delivered` is downstream of
# `shipped`, and an order that jumped straight to it still needs the
# "it is on its way" mail somebody may be waiting for.
SHIPPED_ONWARD = {"shipped", "delivered"}

# And the same wider net for the pickup note. `collected` is downstream of
# `ready`, so an order that jumped straight to it never got told -- which
# on the counter path is usually a walk-in the shop served in one motion,
# and the mail then reads as a receipt for a collection that happened
# rather than a summons. Harmless where it is redundant; the failure the
# other way round is somebody never told their food was waiting, which is
# the entire reason this message exists. Same net as CONFIRMED_ONWARD, and
# the marker makes the wider net safe.
READY_ONWARD = {"ready", "collected"}

# The one fulfilment method a "come and get it" message is true of. A
# shipping order has a van; a `counter` sale was handed over as it was
# made. Absent (an app-orders that predates the pickup slice) is not
# pickup, so nothing is sent and nothing breaks.
PICKUP_METHOD = "pickup"

# The channel setting and the two values that mean "no adapter here". See
# the module docstring: absent must degrade to email, never to silence.
SMS_PROVIDER_SETTING = "notify.sms_provider"
SMS_NOT_CONFIGURED = ("none", "")
SMS_MANUAL = "manual"

# An invoice in one of these still wants money, so the confirmation
# carries the pay door. `void` and `paid` do not.
UNPAID_INVOICE_STATUSES = {"draft", "sent", "partial", "overdue"}

KIND_CONFIRMED = "confirmed"
KIND_SHIPPED = "shipped"
KIND_READY = "ready"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _setting(base, key, default=""):
    """Duplicated on purpose, like every other package that reads
    app_settings -- see docs/logic-decisions.md #4."""
    try:
        for row in object_records.read_collection_records("app_settings",
                                                          base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


def _marker(order_id, kind):
    return f"{ACTOR}:orders/{order_id}:{kind}"


def _sent_markers(base):
    """Every message this handler has already composed, or None when the
    outbox cannot be read at all.

    None is a REFUSAL, not an empty set. The two ways to be wrong here are
    not symmetric: a message this pass skips will be composed by the next
    event on the same record (and there is always a next event, because
    the dispatcher replays), whereas a message sent twice is already in
    somebody's inbox and cannot be taken back. When in doubt, stay quiet
    -- and say WHICH doubt, so "app-email is not installed" never
    masquerades as "already told them".

    Read once per invocation rather than once per message: the outbox is
    append-storage and grows, and scanning it three times to compose three
    mails is the kind of quiet waste that only shows up at volume.
    """
    try:
        rows = object_records.read_collection_records(
            object_email.OUTBOX_COLLECTION, base_dir=base)
    except Exception:
        return None
    return {_text(row.get("source_object_id")) for row in rows}


def _base_url(base):
    """The public origin this shop's links are built from, or "" when the
    operator has not configured one. Never a bare path: a relative URL in
    an email is a link that does nothing in every mail client there is, so
    an unconfigured deployment sends the text without the link rather than
    with a broken one.
    """
    return _setting(base, "portal.base_url").rstrip("/")


def _ensure_track_token(base, order):
    """The order's portal_token, minted here if it has none yet.

    system_order_portal_link mints it too, but handlers run in sorted
    object-id order, so on a hand-entered order this handler composed the
    confirmation BEFORE that one ran: the mail went out without the
    tracking link, and its sent marker then blocked a corrected resend, so
    the customer never got the door at all. Minting here is the same act
    portal_link performs (a fresh token_urlsafe(32), written with
    preserve_read_only, never rotating one that exists), done as a
    compare-and-set so a token another writer minted a moment ago is
    adopted rather than overwritten -- it may already be in an inbox.
    Draft orders get nothing, for portal_link's reason."""
    token = _text(order.get("portal_token"))
    if token or (_text(order.get("status")) or "draft") == "draft" or not order.get("id"):
        return token
    current = order
    for _attempt in range(2):
        try:
            object_records.update_collection_record(
                "orders", order["id"], {"portal_token": secrets.token_urlsafe(32)},
                base_dir=base, actor=ACTOR, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(current))
        except Exception:
            pass  # a concurrent writer won, or our copy was stale: re-read
        current = _order(base, order["id"]) or {}
        token = _text(current.get("portal_token"))
        if token:
            order["portal_token"] = token
            return token
    return ""


def _track_link(base, order):
    origin = _base_url(base)
    if not origin:
        return ""
    token = _ensure_track_token(base, order)
    if not token:
        return ""
    return f"{origin}/orders/track/{token}"


def _pay_link(base, invoice):
    if invoice is None:
        return ""
    token = _text(invoice.get("portal_token"))
    origin = _base_url(base)
    if not token or not origin:
        return ""
    if _text(invoice.get("status")) not in UNPAID_INVOICE_STATUSES:
        return ""
    return f"{origin}/pay/{token}"


def _order(base, order_id):
    if not order_id:
        return None
    try:
        return object_records.get_collection_record("orders", order_id,
                                                    base_dir=base)
    except Exception:
        return None


def _invoice_for(base, order):
    invoice_id = _text(order.get("invoice_id"))
    if not invoice_id:
        return None
    try:
        return object_records.get_collection_record("invoices", invoice_id,
                                                    base_dir=base)
    except Exception:
        return None


def _lines_for(base, order_id):
    try:
        rows = object_records.read_collection_records("order_lines",
                                                      base_dir=base)
    except Exception:
        return []
    lines = [row for row in rows if _text(row.get("order_id")) == order_id]
    lines.sort(key=lambda row: _text(row.get("description")))
    return lines


def _money(base, cents, currency):
    """Whole currency units, never raw minor units. "1200" in a customer's
    email is a bill for twelve hundred of something -- and the one place a
    formatting failure must not become a traceback is the message that
    tells somebody their money moved."""
    try:
        return object_money.format_amount(cents or 0, currency or "USD",
                                          base_dir=base)
    except Exception:
        return f"{cents or 0} (minor units)"


def _shipment_with_tracking(base, order_id):
    """The outbound parcel worth naming: the one that actually carries a
    carrier or a tracking number. Returns None when shipping is not
    installed, when nothing has been dispatched, or when the parcel simply
    has no tracking -- all three of which are "say it shipped, say no more"
    rather than an error.
    """
    try:
        rows = object_records.read_collection_records("shipments",
                                                      base_dir=base)
    except Exception:
        return None
    best = None
    for row in rows:
        if _text(row.get("order_id")) != order_id:
            continue
        if _text(row.get("direction")) == "inbound":
            continue
        if _text(row.get("carrier")) or _text(row.get("tracking_number")):
            best = row
    return best


def _queue(base, *, to, subject, body, marker):
    """One outbox row, or a reason it could not be written. Wrapped whole:
    the outbox belongs to another package (app-email) and a shop that
    never installed it must still be able to take orders."""
    try:
        object_email.enqueue(to, subject, body, base_dir=base,
                             source_object_id=marker)
    except Exception as exc:
        return str(exc)[:200]
    return ""


# --- the three messages ------------------------------------------------------

def _confirmation_body(base, order, lines, invoice):
    currency = _text(order.get("currency")) or "USD"
    number = _text(order.get("number")) or order["id"]
    parts = [f"Hello {_text(order.get('customer_name')) or 'there'},", "",
             f"Thank you -- we have your order {number}.", ""]
    for line in lines:
        description = (_text(line.get("description"))
                       or _text(line.get("product_id")) or "Item")
        quantity = _text(line.get("quantity")) or "1"
        amount = _money(base, line.get("line_total_cents"), currency)
        parts.append(f"  {quantity} x {description} -- {amount}")
    if lines:
        parts.append("")
    parts.append(f"Total: {_money(base, order.get('total_cents'), currency)}")

    track = _track_link(base, order)
    if track:
        parts += ["", f"Follow your order here: {track}"]
    pay = _pay_link(base, invoice)
    if pay:
        # Only when money is genuinely still owed -- see _pay_link. A "pay
        # now" line on a paid order is how a shop gets paid twice.
        parts += ["", f"There is still a balance to settle: {pay}"]
    parts += ["", "We will email you again when it ships.", ""]
    return "\n".join(parts)


def _shipped_body(base, order, shipment):
    number = _text(order.get("number")) or order["id"]
    parts = [f"Hello {_text(order.get('customer_name')) or 'there'},", "",
             f"Your order {number} is on its way.", ""]
    if shipment is not None:
        carrier = _text(shipment.get("carrier"))
        tracking = _text(shipment.get("tracking_number"))
        if carrier:
            parts.append(f"Carrier: {carrier}")
        if tracking:
            parts.append(f"Tracking number: {tracking}")
        if carrier or tracking:
            parts.append("")
    track = _track_link(base, order)
    if track:
        parts += [f"Track it here: {track}", ""]
    return "\n".join(parts)


def _ready_body(base, order):
    """Come and get it -- and say WHERE and BY WHEN if the order knows.

    Short on purpose. This is the message most likely to be read on a
    phone, one-handed, walking; anything below the first two lines will
    not be read at all, so the two lines carry the whole fact.
    """
    number = _text(order.get("number")) or order["id"]
    parts = [f"Hello {_text(order.get('customer_name')) or 'there'},", "",
             f"Your order {number} is ready to collect.", ""]
    # Both read with .get: they belong to the pickup slice, and this
    # message must compose on a box whose orders schema has not got them.
    ready_at = _text(order.get("ready_at"))
    if ready_at:
        parts += [f"Ready since: {ready_at}", ""]
    track = _track_link(base, order)
    if track:
        parts += [f"Your order: {track}", ""]
    parts += ["See you shortly.", ""]
    return "\n".join(parts)


def _sms_channel(base):
    """(provider, note) -- what would carry a text, and what actually will.

    Never raises and never blocks the mail. The channel is a SETTING here
    and the credentials are a connector's problem elsewhere, exactly as
    carrier.provider works: a shop with nothing configured must lose
    nothing, so the email goes either way and this only decides what the
    result gets to claim.
    """
    provider = _setting(base, SMS_PROVIDER_SETTING, "none").lower()
    if provider in SMS_NOT_CONFIGURED:
        return "none", ("no SMS provider configured; the customer was told "
                        "by email")
    if provider == SMS_MANUAL:
        return SMS_MANUAL, ("notify.sms_provider is manual: the email went, "
                            "and the counter texts or phones by hand")
    # A provider was named and there is no adapter on this box to answer to
    # it. Said out loud rather than swallowed: an operator who pasted a
    # name in and heard nothing would reasonably assume texts were going
    # out, and the customer would be the one who found out otherwise.
    return provider, (f"notify.sms_provider names '{provider}', but no SMS "
                      "connector is installed on this server; the customer "
                      "was told by email")


def _refund_body(base, order, refund):
    number = _text(order.get("number")) or order["id"]
    currency = _text(order.get("currency")) or "USD"
    amount = _money(base, refund.get("amount_cents"), currency)
    parts = [f"Hello {_text(order.get('customer_name')) or 'there'},", "",
             f"We have refunded {amount} against your order {number}.", ""]
    reason = _text(refund.get("reason"))
    if reason:
        parts += [f"Reason: {reason}", ""]
    parts += ["Depending on your bank, it can take a few days to appear on "
              "your statement.", ""]
    track = _track_link(base, order)
    if track:
        parts += [f"Your order: {track}", ""]
    return "\n".join(parts)


# --- triggers ----------------------------------------------------------------

def _on_order(base, order_id):
    order = _order(base, order_id)
    if order is None:
        return {"ok": True, "skipped": "order gone"}

    to = _text(order.get("customer_email"))
    if not to:
        # A guest checkout always types one; an order raised by hand in the
        # back office may not have. Say so plainly -- an operator reading
        # "no customer_email" knows exactly what to add, whereas silence
        # looks like a working mailer.
        return {"ok": True, "skipped": "no customer_email on the order",
                "order_id": order_id}

    sent = _sent_markers(base)
    if sent is None:
        return {"ok": True, "skipped": "outbox unreadable; nothing composed",
                "order_id": order_id}

    status = _text(order.get("status"))
    number = _text(order.get("number")) or order_id
    queued, skipped, errors = [], [], {}

    if status in CONFIRMED_ONWARD:
        marker = _marker(order_id, KIND_CONFIRMED)
        if marker in sent:
            skipped.append(KIND_CONFIRMED)
        else:
            error = _queue(
                base, to=to,
                subject=f"Your order {number} is confirmed",
                body=_confirmation_body(base, order, _lines_for(base, order_id),
                                        _invoice_for(base, order)),
                marker=marker)
            (queued.append(KIND_CONFIRMED) if not error
             else errors.setdefault(KIND_CONFIRMED, error))

    if status in SHIPPED_ONWARD:
        marker = _marker(order_id, KIND_SHIPPED)
        if marker in sent:
            skipped.append(KIND_SHIPPED)
        else:
            error = _queue(
                base, to=to,
                subject=f"Your order {number} has shipped",
                body=_shipped_body(base, order,
                                   _shipment_with_tracking(base, order_id)),
                marker=marker)
            (queued.append(KIND_SHIPPED) if not error
             else errors.setdefault(KIND_SHIPPED, error))

    # The pickup note. Gated on fulfillment_method, not only on status:
    # "ready for collection" said to somebody whose parcel is on a van is
    # a customer driving to a shop for nothing. Read with .get, so an
    # app-orders that predates the pickup slice simply never matches.
    sms_note = ""
    if (status in READY_ONWARD
            and _text(order.get("fulfillment_method")) == PICKUP_METHOD):
        marker = _marker(order_id, KIND_READY)
        if marker in sent:
            skipped.append(KIND_READY)
        else:
            _provider, sms_note = _sms_channel(base)
            error = _queue(
                base, to=to,
                subject=f"Your order {number} is ready to collect",
                body=_ready_body(base, order),
                marker=marker)
            (queued.append(KIND_READY) if not error
             else errors.setdefault(KIND_READY, error))

    result = {"ok": True, "order_id": order_id, "queued": queued,
              "skipped_already_sent": skipped}
    if sms_note:
        # Reported, not swallowed: which channel actually carried the one
        # message that a customer is standing somewhere waiting for is
        # exactly the thing an operator needs to be able to check.
        result["sms"] = sms_note
    if errors:
        result["errors"] = errors
    return result


def _order_for_refund(base, refund):
    """Walk a refund back to the order it came off.

    refunds.invoice_id is stamped by app-payments' hook_refunds from the
    payment, and app-shop's checkout stamps invoices.source_order_id, so
    the chain is refund -> invoice -> order. The fallback scan on
    orders.invoice_id catches an invoice raised before source_order_id
    existed, or one converted from an order the other way round -- a
    refund whose order cannot be found is a message not sent, never a
    crash.
    """
    invoice_id = _text(refund.get("invoice_id"))
    if not invoice_id:
        return None
    try:
        invoice = object_records.get_collection_record("invoices", invoice_id,
                                                       base_dir=base)
    except Exception:
        invoice = None
    if invoice is not None and _text(invoice.get("source_order_id")):
        order = _order(base, _text(invoice.get("source_order_id")))
        if order is not None:
            return order
    try:
        rows = object_records.read_collection_records("orders", base_dir=base)
    except Exception:
        return None
    for row in rows:
        if _text(row.get("invoice_id")) == invoice_id:
            return row
    return None


def _on_refund(base, refund_id):
    try:
        refund = object_records.get_collection_record("refunds", refund_id,
                                                      base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "refund gone"}

    order = _order_for_refund(base, refund)
    if order is None:
        return {"ok": True, "skipped": "no order behind this refund",
                "refund_id": refund_id}

    to = _text(order.get("customer_email"))
    if not to:
        return {"ok": True, "skipped": "no customer_email on the order",
                "refund_id": refund_id, "order_id": order["id"]}

    # The refund's own id is in the marker: two refunds against one order
    # are two separate facts, and a customer told about the first but not
    # the second is a support ticket.
    marker = _marker(order["id"], f"refunded/{refund_id}")
    sent = _sent_markers(base)
    if sent is None:
        return {"ok": True, "skipped": "outbox unreadable; nothing composed",
                "order_id": order["id"], "refund_id": refund_id}
    if marker in sent:
        return {"ok": True, "order_id": order["id"], "refund_id": refund_id,
                "queued": [], "skipped_already_sent": ["refunded"]}

    number = _text(order.get("number")) or order["id"]
    error = _queue(base, to=to,
                   subject=f"A refund on your order {number}",
                   body=_refund_body(base, order, refund),
                   marker=marker)
    result = {"ok": True, "order_id": order["id"], "refund_id": refund_id,
              "queued": [] if error else ["refunded"],
              "skipped_already_sent": []}
    if error:
        result["errors"] = {"refunded": error}
    return result


def EVENT(request):
    # The dispatcher's payload carries the RAW verb ("create"/"update");
    # the event NAME uses the participle. Accept both.
    action = _text(request.get("action"))
    action = {"create": "created", "update": "updated",
              "delete": "deleted"}.get(action, action)
    if action not in ("created", "updated"):
        return {"ok": True, "skipped": "not a create or update"}

    record_id = _text(request.get("record_id") or request.get("id"))
    if not record_id:
        return {"ok": True, "skipped": "no record id"}

    collection = _text(request.get("collection"))
    if not collection:
        # An operator poking this by hand over HTTP: infer from what they
        # named rather than refusing on a technicality.
        collection = "refunds" if _text(request.get("refund_id")) else "orders"

    base = _base_dir()
    if collection == "refunds":
        return _on_refund(base, record_id)
    if collection == "orders":
        return _on_order(base, record_id)
    return {"ok": True, "skipped": f"nothing to say about {collection}"}


# EVENT is the verb the change dispatcher calls handlers with (see
# object_change_dispatch); POST stays as an alias so an operator can poke
# the handler by hand over HTTP. The alias is not decoration -- a handler
# shipped with only POST silently matched nothing in production once, and
# every handler in this house has carried both ever since.
POST = EVENT
