"""action_checkout -- a basket becomes an order AND the bill for it.

POST {session_token, customer_email, customer_name?, confirm_prices?,
      preview?, customer_note?, gift_message?, fulfillment_method?,
      pickup_slot_id?, pay_at_pickup?, promo_code?, gift_card_code?}

This is where browsing turns into a commitment, so it is where every
check happens at once:

- the products are still for sale,
- the prices still match what the shopper agreed to,
- the stock is there.

All of them are reported TOGETHER. Telling somebody about one problem,
letting them fix it, then revealing the next is how a checkout gets
abandoned -- and it is the easiest thing in the world to get wrong by
returning on the first failure.

Price disagreement is a hard stop with both numbers shown, not a silent
resolution in either direction. Accepting the new price on the shopper's
behalf is a bait-and-switch; honouring a three-week-old basket forever is
an open-ended liability. `confirm_prices: true` is the shopper saying yes
to the current prices, having seen them.

**Stock is HELD here and moved nowhere.** The order is created as a
draft; stock moves and the order confirms when money actually arrives
(system_shop_fulfillment). Decrementing on checkout would make every
abandoned payment a phantom sale -- but checking against on hand alone,
which is what this did until 2026-11-30, made every unpaid order
invisible to the next one: a simulated race sold one unit to two orders
and three to ten, and sequential checkouts did the same. The owner's
decision: "if i order online and drive to the damn store i expect it to
still be there when i arrive". So the order RESERVES (orders.reserves_stock):
the gate judges a basket by what is AVAILABLE -- on hand less what live
online orders hold (object_reservations) -- and the order's lines are the
hold. A hold becomes the stock move when the goods leave, ends when the
order is cancelled, and an unpaid one lapses (object_pickup.hold_lapsed):
after pickup.hold_minutes for a shopper paying online, at the end of the
window plus pickup.grace_minutes for one paying at pickup.

The race is CLOSED for stock, not pretended away. The gate is a read and
two shoppers can both pass it for the last unit; what stops the second is
the locked check on order_lines (app-orders system_stock_hold), which
object_records runs under the "stock" lock for every writer, so the
second line sees the first. When it refuses, this object deletes the
half-written order, releases the cart and answers 409 with what is left
-- before any invoice, redemption, card debit or slot count exists.

**The invoice is raised here too, already issued.** An order with no
invoice gives the buyer nothing to pay: the money is owed and there is no
document saying so and no door to walk through. The invoice is created
"sent" rather than "draft" because checkout IS the issuing act -- the
shopper has committed, and a draft would mean somebody in the back office
must press a button before the person standing at the counter can hand
over money. The response carries the pay link for the same reason.

**The order's own tracking token is minted here too.** This shop's
default sale is a guest checkout -- an email address and no account -- so
this response and the confirmation email are the only two places the
buyer will ever be handed a way back to their own order. Waiting for
system_order_portal_link (a post-commit reaction) would mean returning a
checkout response with no `track_path` in it, which is the one moment the
link is most obviously wanted. The handler tolerates a token that already
exists, so minting it early costs nothing and races with nothing.

If the invoice cannot be raised, the ORDER STILL STANDS. Losing a sale to
an invoicing hiccup is the expensive failure; an order without an invoice
is visible, and the period biller or an operator can raise one. So only
the invoice block is wrapped -- never the order.

**Tax and postage are charged here, or the shop is losing money and
breaking the law.** Four settings say how (all absent = a shop that
charges neither, which is exactly what it did before):

  shop.tax_rate_bps            basis points, 1500 = 15%; 0 = no tax
  shop.tax_shipping            is the postage part of the taxable base?
  shop.shipping_flat_cents     one flat charge; 0 = shipping disabled
  shop.shipping_free_over_cents  free over this basket size; 0 = never

The arithmetic itself is object_cart.checkout_totals and nothing here
recomputes any part of it -- this file only writes down what that fold
said. Retrofitting tax later would mean restating invoices that have
already been sent, which is why a flat honest rate now beats a clever
one afterwards.

**Postage is an invoice LINE, tax is an invoice TOTAL.** The line is
because a customer must be able to see what the delivery cost instead of
finding it welded into a number they cannot check, and because it keeps
the invoice's subtotal the sum of its own lines. The tax is a total
because invoices already carry a tax_cents field that means exactly
this, and inventing a "Sales tax" pseudo-line beside a real field would
give the same money two homes.

The seam that used to be written down here is closed (decision 2, the
owner's, 2026-11-30). invoice_totals restated a checkout invoice's tax as
the sum of its lines' line_tax_cents, and only the postage line carried
one, so an edited line dropped the tax on the goods (finding M1). Now
EVERY taxable line is stamped with the rate and its share of the tax --
computed once over the taxable sale and shared out by
object_lines.allocate_tax, the odd cent to the line with the largest
remainder, so the shares add up to exactly the single rounding above and
no cent drifts -- and invoice_totals no longer folds an issued invoice at
all. A discount line carries the rate of what it discounts.
The ORDER records tax_cents, the postage (shipping_cents) and the basket
discount (discount_cents, orders v14), and a total_cents that is subtotal -
discount + shipping + tax; its subtotal stays goods-only. Neither postage
nor the discount is an order line, which is why they are stored: the
order's fold (order_totals) cannot see them otherwise, and used to restate
the order to its goods plus tax (finding M2). Both are stamped through the
schema check, so a shop on an older orders schema still checks out.
invoice.

**Special instructions and a gift message: two fields, not a subsystem.**
customer_note is what the shopper needs the PACKER to know ("leave it
with the neighbour"), gift_message is what should be printed on the slip.
Both are optional, both are stamped on the cart, and both are stamped on
the ORDER through the same `_has_field` check shipping_cents uses -- the
picker and the packer read the order, and a note that lives only on a
basket is a note nobody in the warehouse ever sees. Until orders declares
those two columns the values stay on the cart rather than being written
into a column that does not exist, and the response says so
(`notes_on_cart_only`) instead of pretending the packer will get them:
the failure that prevents is a birthday message the shopper typed, the
shop charged for, and nobody ever printed.

**Per-line instructions travel; per-line deltas travel as MONEY.** A
basket line may carry `line_note` ("no onions") and `modifier_cents`
("oat milk +60c"). The note lands on the order line, where the kitchen
ticket reads it, and touches no total anywhere -- an instruction is not a
term of the sale. The delta is money, so it is inside every total this
file writes: object_cart.checkout_totals already folded it into
line_total_cents, the order line records it alongside the base price, and
the invoice line carries it in its EFFECTIVE unit price so the bill is
still an ordinary quantity x price document that multiplies out. Money
that reaches one total and not another is the failure this whole file is
arranged to prevent, which is why the delta is never a column sitting
beside a total that ignores it.

**What an extra costs is the shop's, here as in the basket.** A line's
modifier_cents is stamped by action_cart from the prices the product
declares (products.modifiers) for the extras the line names; this file
re-checks it against the live list exactly as it re-checks the unit price
(object_cart.line_money_problems, folded into checkout_blockers). A changed
extra is a price change the shopper confirms; a delta with no declared
extra behind it -- a basket priced by its client before that was refused
-- is a line that cannot be sold. The extras' NAMES go on the order line's
note and the invoice line's description, so the cook makes what was paid
for and the payer can see what the difference was.

**The clock is the server's.** `today` decides whether a promotion has
started or ended; `now` (below) decides whether a collection time is too
soon. Both used to be read from the request -- and this object is public,
so `today: "2020-07-01"` redeemed a code that ended in 2020. They are
honoured only from an in-process caller (no `_identity`, which the server
sets on every HTTP execution and a client cannot remove), which is how the
tests and the daemon pin a date; a request that came over HTTP gets the
real one.

There is deliberately no gift FLAG. The packing slip carries no prices by
construction (site_packing_slip), so every parcel is already gift-safe,
and a flag somebody forgets to tick is exactly how a present arrives with
the amount paid stapled to it. The message is about warmth, not secrecy.

**A collection time is checked here and held by nothing.**
`fulfillment_method` (shipping | pickup | delivery | counter) and
`pickup_slot_id` are the two arguments that turn this into a counter
shop's checkout. When the method is `pickup` the slot must exist, be
open, be in the future, be past the shop's lead time, and have room --
and every one of those failures is reported ALONGSIDE the price, stock
and availability blockers above, in the same response, never returned
early on its own. That is not a style choice: a shopper told about a
dead slot, who fixes it, and is then told about a price change is a
shopper who has abandoned the basket, and this file is arranged the way
it is precisely to make that impossible.

A SHIPPING ORDER IS UNTOUCHED BY EVERY LINE OF IT. No method, or
`shipping`, means the gate reads no slots, adds no blockers, and writes
no new field -- orders.fulfillment_method defaults to `shipping`, so an
order raised by a shop that has never heard of pickup is byte-for-byte
the order it was before. That is the regression that matters most here
and it holds by construction rather than by a condition somebody has to
remember.

**An unpaid booking's hold lapses.** orders_taken is a counter checkout
adds one to, and nothing took one off, so a shopper who checked out and
never paid held their window forever -- one unpaid order filled a café's
6pm. The gate (and the picker, and the next-free suggestion) now judge a
window by object_pickup's live count: the counter less the bookings whose
order is cancelled, or is still an unpaid draft raised more than
`pickup.hold_minutes` ago (default 30; 0 = holds never lapse). The counter
itself is not written; see object_pickup for why this is a derived count
and not a daemon sweeper, and what it costs. `pay_at_pickup: true` (a
pickup order, in a shop that sets pickup.pay_at_pickup) is the exception:
that shopper is not meant to have paid, so their place and their goods
are held until the window ends plus pickup.grace_minutes.

**The race is real and is not pretended away.** Two shoppers can both
pass this gate for the last place in a 6pm window (the stock gate used
to share this race; the locked check above closed it for goods, not for
places): the check is a read and there is no lock. It is
accepted deliberately at this scale rather than paid for with a
reservation ledger nobody has needed yet -- the same honest posture
hook_wallet_entries documents for its own check-then-append. Two things
make it survivable. The loser finds out BEFORE PAYING, because the gate
runs before the order and the invoice exist. And the refusal NAMES THE
NEXT FREE SLOT, because "that time is full" sends somebody away while
"that time is full, the next one is 18:30" keeps the sale. When the race
is genuinely lost -- both increments land -- pickup_slots.orders_taken
comes to exceed capacity, and that is visible on the row it happened to,
which is what lets a shop ring somebody instead of finding out when they
turn up.

The bookability rule is duplicated here rather than imported from
app-pickup's action_pickup_slots, and the duplication is named in both
files: this package cannot execute another package's object as a
function, and a checkout that reached across for it would refuse orders
on a box where the pickup app is installed but its objects are not on
this root. Both read the same setting (`pickup.lead_minutes`) so the
picker and the gate cannot disagree about what "too soon" means.

**A DISCOUNT IS A PRICE. A GIFT CARD IS TENDER.** Two arguments arrive
here that both make a bill smaller, and everything about how they are
recorded follows from the fact that they are not the same kind of thing.

`promo_code` reduces what the goods COST. It therefore goes through
object_cart.checkout_totals like every other number on this sale, and it
comes off the taxable base BEFORE tax is computed -- which is not a
preference but what every jurisdiction levying a sales or value-added tax
requires, because tax is owed on the consideration and a seller's own
price reduction reduces it. On the invoice it is a LINE, negative, so the
invoice total stays the sum of its own lines and the customer can see
what came off instead of finding it welded into a number they cannot
check. The terms are STAMPED on the redemption row at the moment of use
(doctrine #1), so a promotion edited next month never restates what
somebody already got, and the arithmetic and the refusals both live in
object_promotions -- pure, tested without a data directory, the same
posture object_rates keeps for rate cards.

`gift_card_code` reduces what is OWED. A gift card is money the customer
already gave this shop, so it changes no price and no taxable base: the
order's total_cents stays the value of the sale, and the card is applied
after tax as `amount_due_cents`. Treating it as a discount would let a
shop sell $100 of goods and remit tax on $60. The debit is written
against the wallet through the EXISTING hook_wallet_entries gate, ASKED
IN PROCESS -- a trusted server-side write bypasses hooks by design, which
is exactly why the gate has to be consulted explicitly rather than
assumed -- so a card cannot overdraw, and the refusal a customer sees is
the same sentence that gate gives everybody else. The matching payment is
an ordinary payments row, because tender is a payment and this shop
already knows what one of those is.

**A preview writes NOTHING.** No redemption, no wallet debit, no payment,
no backorder. That is stated here because it is the one property of this
whole block that a refactor could quietly break: a preview exists so
somebody can see what they would owe, and a preview that burned a
single-use code or drained a gift card would be the shop charging people
for looking. The writes all live below the `preview` return, and the
`preview` return is above every one of them.

**Out of stock is now three answers, not one** -- see
object_cart.checkout_blockers. `refuse` (the default, and every product
that has never heard of the field) blocks exactly as it always has;
`allow` accepts the line, records a backorders row and marks the order
line so the warehouse does not send goods that are not there; `notify`
still refuses but writes down who wanted it. The default is what makes
this safe: a shop that has configured nothing behaves byte-for-byte as it
did before.

KNOWN GAP, stated rather than hidden: marking the ORDER LINE backordered
needs an order_lines column that app-orders does not declare yet, and
keeping a backordered line out of a shipment needs a condition in
app-shipping's action_create_shipment / system_order_fulfillment. Neither
package is this slice's to change. The stamp here is schema-aware (it
writes the field the day it exists and nothing before), the backorders
ROW carries the fact in the meantime, and tests/test_reorder.py holds
both halves as strict xfails -- the same thing tests/test_dropship.py did
for its two conditions, and for the same reason: a green test over a
shelf that silently ships is worse than a red one.
"""

import os
import secrets
from datetime import date, datetime, timedelta

import object_cart
import object_collections
import object_execution
import object_ids
import object_lines
import object_pickup
import object_promotions
import object_access
import object_records
import object_reservations
import object_schemas
import object_stock
import object_wallet
import python_object_runtime

ACTOR = "action_checkout"

DEFAULT_DUE_DAYS = 14


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _truthy(value):
    return _text(value).lower() in ("true", "1", "yes", "on")


def _setting(base, key, default):
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


def _int(value, default=0):
    try:
        return int(_text(value) or default)
    except (TypeError, ValueError):
        return default


def _has_field(base, collection, field):
    """Does this collection's schema declare `field` yet?

    Asked rather than assumed because orders is due to gain a
    shipping_cents column and this file wants to fill it the day it
    appears, without a migration and without writing a field that does
    not exist into a shop that has not upgraded. Any failure to read the
    schema answers "no": a missing column costs an itemisation, a
    rejected write would cost the order.
    """
    try:
        schema = object_schemas.get_schema(collection, base_dir=base)
    except Exception:
        return False
    return any(f.get("name") == field for f in schema.get("fields") or [])


def _invoice_description(line, extras=()):
    """The line as the payer should read it.

    A latte at 4.00 billed at 4.60 with nothing saying why is the kind of
    small unexplained difference that turns into a phone call, so a line
    carrying a delta says so in its own description -- and names the
    extras it paid for when the line says which. Only when there IS one:
    every existing invoice line reads exactly as it did.
    """
    description = _text(line.get("description"))
    modifier = int(line.get("modifier_cents") or 0)
    if not modifier:
        return description
    named = ", ".join(extras)
    return f"{description} ({named + ' ' if named else ''}+{modifier / 100:.2f})"


def _kitchen_note(line, extras):
    """What the cook reads on the order line: the extras that were paid
    for, then whatever the shopper typed. The extras first, because they
    are what the money says was ordered; a line with none reads exactly as
    it did."""
    note = _text(line.get("line_note"))
    if not extras:
        return note
    return "; ".join([*extras, note] if note else extras)


def _in_process(request):
    """Is this call from server code rather than over HTTP?

    The server puts `_identity` on every HTTP execution, overwriting
    whatever the body said, so its absence means an in-process caller --
    a test, the daemon, another object. Only those may pin the clock; see
    the module docstring.
    """
    return "_identity" not in request


def _tax_and_shipping_settings(base):
    """The four numbers that decide what this sale costs beyond the goods.

    All default to 0/off, so a shop that has configured nothing charges
    nothing extra and its invoices look exactly as they did yesterday --
    absent configuration must read as "this shop does not do that", never
    as a broken tax line.
    """
    return {
        "tax_rate_bps": _int(_setting(base, "shop.tax_rate_bps", 0)),
        "tax_shipping": _truthy(_setting(base, "shop.tax_shipping", "")),
        "shipping_flat_cents": _int(_setting(base, "shop.shipping_flat_cents", 0)),
        "free_over_cents": _int(_setting(base, "shop.shipping_free_over_cents", 0)),
    }


def _pay_path_for_order(base, order_id, *, access):
    """The pay link an already-checked-out order was given, if it has one.

    Everything here is best-effort on purpose: a retry must hand back the
    SAME door rather than mint a second invoice, but an order whose invoice
    or token cannot be found is still a perfectly good order. The caller
    gets no link instead of an error.
    """
    try:
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        order = access.fenced_row("orders", object_records.get_collection_record("orders", order_id, base_dir=base))
        invoice_id = _text(order.get("invoice_id"))
        if not invoice_id:
            return ""
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        invoice = access.fenced_row("invoices", object_records.get_collection_record("invoices", invoice_id,
                                                       base_dir=base))
        token = _text(invoice.get("portal_token"))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return ""
    return f"/pay/{token}" if token else ""


def _track_path_for_order(base, order_id, *, access):
    """The tracking link an already-checked-out order was given.

    Same best-effort posture as _pay_path_for_order, and for the same
    reason: a shopper who double-clicked must get the SAME door back, and
    an order whose token cannot be read is still an order.
    """
    try:
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        order = access.fenced_row("orders", object_records.get_collection_record("orders", order_id, base_dir=base))
        token = _text(order.get("portal_token"))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return ""
    return f"/orders/track/{token}" if token else ""


def _products(base, product_ids, *, access):
    out = {}
    for product_id in product_ids:
        try:
            # access: storefront catalog: products and pickup slots are shown to shoppers, by design
            row = access.fenced_row("products", object_records.get_collection_record(
                "products", product_id, base_dir=base))
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            row = None
        if row:
            out[product_id] = row
    return out


def _on_hand(base, products):
    """What this basket may be PROMISED, for the products it touches, and
    which of them the shop actually tracks.

    Available, not on hand: the level less what live online orders are
    holding (object_reservations). On hand alone is how one unit was sold
    to two orders and three to ten -- stock moves only when money arrives,
    so every unpaid order was invisible to the next one.

    A service or a digital download has no stock level, and treating "no
    level recorded" as "none available" would refuse to sell the things
    that are always available.
    """
    # products.product_type: physical | digital | service | subscription |
    # asset. Only the first and last are things that sit on a shelf and
    # can run out; a download or an hour of work never does.
    tracked = {pid for pid, row in products.items()
               if object_reservations.tracked(row)}
    levels = {}
    for product_id in tracked:
        try:
            levels[product_id] = object_stock.total_quantity(
                product_id, base_dir=base)
        except object_collections.CollectionNotFoundError:
            continue               # no stock ledger installed: not tracked
        except Exception as exc:
            # Skipping it here is what availability() reads as "not
            # tracked", so a basket of five sold against two on the shelf.
            raise StockUnreadable(str(exc)[:160]) from exc
    if levels:
        try:
            held = object_reservations.read_holds(base)
        except object_reservations.HoldsUnreadable as exc:
            raise StockUnreadable(str(exc)[:160]) from exc
        levels = {pid: level - held.get(pid, 0) for pid, level in levels.items()}
    return levels, tracked


class StockUnreadable(Exception):
    """A tracked product's level could not be read: an unknown, not
    "always available"."""


# --- the collection-time gate ------------------------------------------------
#
# Everything from here to POST is inert for a shipping order: _pickup_gate
# returns before it reads anything at all unless the request names a
# method that is not `shipping`.

FULFILLMENT_METHODS = ("shipping", "pickup", "delivery", "counter")

DEFAULT_LEAD_MINUTES = 30


def _moment(value):
    """An ISO datetime as naive local wall-clock, or None.

    Same normalisation app-pickup's own objects perform, and for the same
    reason: every time in this repo is the shop's own clock, and comparing
    one aware value against a naive one raises -- which would turn a
    single oddly-typed slot into a checkout that refuses everybody.
    """
    text = _text(value)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


def _lapsed_holds(base, now, slots=(), *, access):
    """{slot_id: bookings whose hold has lapsed} -- object_pickup decides;
    this only reads. Fails closed: orders, invoices or payments that cannot
    be read lapse nothing, so the window looks as full as its counter says.
    A box with no payments collection has simply taken no payments.
    """
    def rows(collection, *, absent):
        try:
            # access: shared count (unfenced; never refuses; none of its rows is returned)
            return object_records.read_collection_records(collection, base_dir=base)
        except object_collections.CollectionNotFoundError:
            return absent
        except Exception:
            return None

    # Capacity: which bookings still hold a window is counted over every
    # booking, its bill and its payments, whatever require rule the caller
    # is held to. A hidden payment would lapse a paid booking's hold and
    # sell its place twice. Nothing of these rows is answered (only how many places a
    # window has left), so a row hidden from the caller is counted, not
    # refused: refusing would let any "own rows" rule close every window.
    orders = rows("orders", absent=[])
    invoices = rows("invoices", absent=[])
    payments = rows("payments", absent=[])
    if orders is None or invoices is None:
        return {}
    minutes = object_pickup.hold_minutes(_setting(base, "pickup.hold_minutes", ""))
    grace = object_pickup.grace_minutes(_setting(base, "pickup.grace_minutes", ""))
    return object_pickup.lapsed_holds(
        orders, now=now, minutes=minutes, grace=grace,
        slot_ends=object_pickup.ends_by_slot(slots),
        paid_invoice_ids=object_pickup.paid_invoice_ids(invoices, payments))


def _slot_has_room(slot):
    return _int(slot.get("orders_taken"), 0) < _int(slot.get("capacity"), 0)


def _next_free_slot(slots, *, earliest, location, exclude_id=""):
    """The soonest window somebody could actually be given instead.

    Searched at the SAME location as the one they asked for, because
    offering a customer a time at the other branch is not an offer. Ties
    are broken by start time and nothing else -- the next free slot is
    simply the next one.
    """
    candidates = [slot for slot in slots
                  if _text(slot.get("id")) != exclude_id
                  and _truthy(slot.get("is_open") or "true")
                  and _text(slot.get("location_id")) == location
                  and _slot_has_room(slot)]
    dated = [(moment, slot) for moment, slot in
             ((_moment(slot.get("starts_at")), slot) for slot in candidates)
             if moment is not None and moment >= earliest]
    if not dated:
        return None
    dated.sort(key=lambda pair: pair[0])
    return dated[0][1]


def _and_the_next_one(slot):
    """The half of a refusal that keeps the sale.

    "That time is full" sends somebody away. "That time is full, the next
    one is 18:30" is the same fact with somewhere to go, and it costs one
    sentence.
    """
    if slot is None:
        return (" There is no other free collection time on the board -- "
                "contact the shop.")
    return f" The next free collection time is {_text(slot.get('starts_at'))}."


def _pickup_gate(base, request):
    """Everything the collection time can be wrong about, gathered at once.

    Returns {method, slot, problems, next_free}. `problems` is a list of
    sentences, and it is a LIST rather than a first-failure return for
    exactly the reason the price/stock checks above are: the caller folds
    it in with theirs and reports the lot together.

    A blank or `shipping` method returns immediately, having read nothing:
    a shop that does not do pickup must not pay a collection scan per
    checkout, and more importantly must not be able to acquire a pickup
    refusal by accident.
    """
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    method = _text(request.get("fulfillment_method")).lower()
    empty = {"method": "", "slot": None, "problems": [], "next_free": None,
             "pay_at_pickup": False}
    if _truthy(request.get("pay_at_pickup")):
        # Paying at the counter is a promise to turn up at a time, so it
        # only exists for an order that has one -- and only in a shop that
        # offers it, because such an order holds its goods until its
        # window closes (object_pickup.hold_lapsed) rather than for the
        # half hour an unpaid online order gets.
        if method != "pickup":
            return {**empty, "method": method,
                    "problems": ["Paying at collection is only for collection "
                                 "orders (fulfillment_method pickup)."]}
        if not _truthy(_setting(base, "pickup.pay_at_pickup", "")):
            return {**empty, "method": method,
                    "problems": ["This shop takes payment online for collection "
                                 "orders (pickup.pay_at_pickup is off)."]}
        empty = {**empty, "pay_at_pickup": True}
    if not method or method == "shipping":
        return empty

    if method not in FULFILLMENT_METHODS:
        return {**empty, "method": method,
                "problems": [f"'{method}' is not a way this shop can fulfil an "
                             f"order. Choose one of: "
                             f"{', '.join(FULFILLMENT_METHODS)}."]}

    if method != "pickup":
        # delivery and counter are stated facts about how this order is
        # fulfilled and book nothing: there is no slot board for the van or
        # the till, and inventing one here would be a rule nobody asked for.
        return {**empty, "method": method}

    slot_id = _text(request.get("pickup_slot_id"))
    now = (_moment(request.get("now")) if _in_process(request) else None) \
        or datetime.now()
    lead = max(0, _int(_setting(base, "pickup.lead_minutes", ""),
                       DEFAULT_LEAD_MINUTES))
    earliest = now + timedelta(minutes=lead)

    try:
        # access: storefront catalog: products and pickup slots are shown to shoppers, by design
        slots = access.fenced("pickup_slots", object_records.read_collection_records("pickup_slots",
                                                       base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        # The pickup app is not installed on this box. Refusing is the only
        # honest answer -- the shopper asked for a collection time and this
        # shop has no board of them -- and it is a refusal rather than a
        # silent downgrade to shipping, because quietly posting somebody
        # their lunch is worse than telling them no.
        return {**empty, "method": method,
                "problems": ["This shop is not taking collection orders "
                             "(no pickup slots are configured)."]}
    # Judged by the live count: a booking whose hold lapsed holds no place.
    slots = object_pickup.with_live_count(slots, _lapsed_holds(base, now, slots, access=access))

    if not slot_id:
        free = _next_free_slot(slots, earliest=earliest, location="")
        return {**empty, "method": method, "next_free": free,
                "problems": ["Choose a collection time." + _and_the_next_one(free)]}

    slot = next((row for row in slots if _text(row.get("id")) == slot_id), None)
    if slot is None:
        free = _next_free_slot(slots, earliest=earliest, location="")
        return {**empty, "method": method, "next_free": free,
                "problems": ["That collection time is not on the board any "
                             "more." + _and_the_next_one(free)]}

    location = _text(slot.get("location_id"))
    problems = []
    starts = _moment(slot.get("starts_at"))

    if not _truthy(slot.get("is_open") or "true"):
        problems.append("The shop is not taking orders for that collection "
                        "time.")
    if starts is None:
        problems.append("That collection time cannot be read.")
    elif starts <= now:
        problems.append(f"That collection time ({_text(slot.get('starts_at'))}) "
                        f"has already passed.")
    elif starts < earliest:
        # The one refusal that should be impossible to reach through a
        # picker, and is checked anyway: action_pickup_slots never OFFERS a
        # slot inside the lead time, so arriving here means the id was
        # typed, kept from an old page, or guessed.
        problems.append(f"That collection time is too soon -- this shop needs "
                        f"{lead} minutes' notice.")
    if not _slot_has_room(slot):
        problems.append(f"That collection time is full: it takes "
                        f"{_int(slot.get('capacity'), 0)} orders and "
                        f"{_int(slot.get('orders_taken'), 0)} have been taken.")

    free = None
    if problems:
        free = _next_free_slot(slots, earliest=earliest, location=location,
                               exclude_id=slot_id)
        problems[-1] += _and_the_next_one(free)
    return {"method": method, "slot": slot, "problems": problems,
            "next_free": free, "pay_at_pickup": empty["pay_at_pickup"]}


# --- the money gates ---------------------------------------------------------
#
# Both are inert unless the request names a code, for the same reason
# _pickup_gate is inert for a shipping order: a shop that runs no
# promotions and sells no gift cards must not pay a collection scan per
# checkout, and must not be able to acquire a refusal by accident.


def _rows(base, collection, *, access):
    """Rows of a record the shopper names (a promotion or gift card by its
    code): one hidden from them reads exactly like one that does not exist,
    so the answer is no oracle for codes."""
    try:
        # access: a promotion or gift card found by the code the shopper typed; a hidden one reads as missing
        return access.fenced(collection, object_records.read_collection_records(collection, base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return None


def _evidence(base, collection, relevant, *, access):
    """Every row of ``collection``, for a gate that sums or counts them (a
    card's balance, the open notify rows), or None when
    it cannot be read. A require rule must not make the sum smaller, so the
    rows are read whole and the checkout is refused when a rule hides any
    ``relevant`` row from the caller."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except Exception:
        return None
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


def _call(object_id, payload, *, method="POST"):
    """Run another installed object in process -- the same mechanism
    system_shop_fulfillment uses to reach app-shipping, and
    action_resolve_dispute uses to reach hook_refunds.

    Returns (result, error). A missing object (the app is simply not
    installed) is an error string, never an exception.
    """
    try:
        runtime = python_object_runtime.PythonObjectRuntime()
        outcome = object_execution.execute_object(
            runtime,
            object_execution.ObjectExecutionRequest(
                object_id, method=method, payload=payload))
    except Exception as exc:
        return None, str(exc)[:200]
    if not outcome.ok:
        message = getattr(outcome.error, "message", "") if outcome.error else ""
        return None, _text(message)[:200] or f"{object_id} failed"
    return outcome.result, ""


def _promotion_gate(base, request, subtotal_cents, postage_cents, today):
    """Everything a discount code can be wrong about, gathered at once.

    Returns {code, promo, problems, discount_cents, applies_to}. `problems`
    is a LIST, from object_promotions.blockers, and it is folded in with
    the price, stock and collection-time problems below rather than
    returned on its own -- a shopper told their code expired, who fixes
    that and is then told the basket is too small, has left.

    No code returns immediately having read nothing.
    """
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    empty = {"code": "", "promo": None, "problems": [], "discount_cents": 0,
             "applies_to": "goods"}
    code = object_promotions.normalize_code(request.get("promo_code"))
    if not code:
        return empty

    promotions = _rows(base, "promotions", access=access)
    if promotions is None:
        # No promotions app on this box. An honest refusal beats silently
        # ignoring a code the shopper believes they are getting.
        return {**empty, "code": code,
                "problems": [f"There is no promotion with the code '{code}'."]}
    found = object_promotions.resolve(code, promotions, on_date=today)
    # The use limits are a count over every redemption, whatever require
    # rule the shopper is held to (a hidden one counted as unused hands the
    # code out once too often; refusing would let an "own rows" rule close
    # the code to every shopper). Only the yes/no comes back.
    try:
        # access: shared count (unfenced; never refuses; none of its rows is returned)
        redemptions = object_records.read_collection_records(
            "promotion_redemptions", base_dir=base)
    except Exception:
        redemptions = None
    if redemptions is None:
        # The limits cannot be counted, and a limit that cannot be counted
        # has not been met. Refusing is the safe direction: a code honoured
        # once too often is money, a code refused once is an email.
        return {**empty, "code": code,
                "problems": ["That code cannot be checked right now (the "
                             "redemption log is unreadable)."]}

    promo = found
    problems = object_promotions.blockers(
        promo, subtotal_cents, _text(request.get("customer_email")),
        redemptions, on_date=today, code=code)
    if problems:
        return {**empty, "code": code, "promo": promo, "problems": problems}
    return {"code": code, "promo": promo, "problems": [],
            "discount_cents": object_promotions.discount_for(
                subtotal_cents, postage_cents, promo),
            "applies_to": object_promotions.applies_to(promo)}


def _gift_card_gate(base, request):
    """The card, its balance, and every reason it cannot be spent.

    Returns {code, wallet, problems, available_cents}. The balance is
    SUMMED FROM THE ENTRIES rather than read off wallets.balance_minor,
    for the reason hook_wallet_entries states about its own gate: that
    number is a rollup, and a decision that leans on a derived value it
    could recompute is a decision that authorises a debit against money
    which does not exist the moment the rollup goes stale.

    This only decides how much to OFFER. The authoritative refusal comes
    from hook_wallet_entries at the moment of the debit, which is asked
    in process below -- there is exactly one gate on this ledger and it
    is not this function.
    """
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    empty = {"code": "", "wallet": None, "problems": [], "available_cents": 0}
    code = _text(request.get("gift_card_code")).upper()
    if not code:
        return empty

    wallets = _rows(base, "wallets", access=access)
    if wallets is None:
        return {**empty, "code": code,
                "problems": [f"There is no gift card with the code '{code}' "
                             f"(this shop has no wallets)."]}
    wallet = next((row for row in wallets
                   if _text(row.get("code")).upper() == code), None)
    if wallet is None:
        return {**empty, "code": code,
                "problems": [f"There is no gift card with the code '{code}'."]}

    problems = []
    if not _truthy(wallet.get("is_active") or "true"):
        problems.append(f"The gift card {code} is not active.")

    entries = _evidence(base, "wallet_entries",
                        lambda row: _text(row.get("wallet_id")) == _text(wallet.get("id")),
                        access=access)
    if entries is None:
        return {**empty, "code": code, "wallet": wallet,
                "problems": problems + [
                    f"The balance of gift card {code} cannot be read, so it "
                    f"cannot be spent right now."]}
    balance = sum(_int(row.get("amount_minor"))
                  for row in entries
                  if _text(row.get("wallet_id")) == _text(wallet.get("id")))
    if balance <= 0:
        problems.append(f"The gift card {code} has nothing left on it.")

    return {"code": code, "wallet": wallet, "problems": problems,
            "available_cents": max(0, balance)}


def _spend_the_card(base, wallet, amount_cents, *, order_id, invoice_id,
                    today, owner_id, access):
    """Debit the wallet and record the tender. Returns (applied, error).

    **THE GATE IS ASKED, NOT ASSUMED.** hook_wallet_entries is the one
    authority on whether a wallet can afford a debit -- it sums the
    entries rather than trusting the balance rollup, and it documents its
    own check-then-append race honestly. A trusted server-side write like
    this one BYPASSES hooks by design, so the only way to be under that
    gate is to ask it in process and surface its refusal verbatim, which
    is exactly what action_resolve_dispute does with hook_refunds. A
    second opinion written here would be a second ceiling to get wrong,
    and would quote a customer a different answer depending on which door
    their spend came through.

    Fails CLOSED: a gate that cannot be consulted has not said yes.

    **The order of the two writes, and the compensation.** The debit is
    taken first and the payment recorded second, because a payment
    against an untouched card is the shop giving away goods. If the
    payment cannot be written the debit is REVERSED by a compensating
    credit -- the ledger's own correction mechanism, never an edit or a
    delete, exactly as refunds correct payments and reversing journals
    correct postings. The customer's balance ends where it started and
    the checkout says what happened.
    """
    wallet_id = _text(wallet.get("id"))
    wanted = int(amount_cents)

    def compose(rows):
        # Asked again on every attempt, against the rows that attempt read:
        # the balance the gate offered was read before the order was
        # written, and another checkout may have spent the card since.
        amount = min(wanted, object_wallet.balance_of(rows))
        if amount <= 0:
            raise object_wallet.Refused(
                f"the gift card {_text(wallet.get('code'))} has nothing left on "
                f"it (it was spent by another checkout a moment ago), so it was "
                f"not charged")
        return {
            "id": object_ids.new_uuid4(),
            # Negative: money leaving. The sign convention is the ledger's.
            "amount_minor": str(-amount),
            "kind": "debit",
            "description": f"Spent at checkout on order {order_id[:8].upper()}",
            "reference": f"orders/{order_id}",
            # Provenance, so a replayed checkout finds its own marker instead
            # of charging the card twice (docs/logic-decisions.md #7) -- and
            # wallet_entries declares it unique, so the ledger enforces it.
            "generated_from": f"checkout/{order_id}",
            "owner_id": _text(wallet.get("owner_id")) or owner_id,
        }

    def gate(entry):
        verdict, error = _call("hook_wallet_entries",
                               {"action": "create", "collection": "wallet_entries",
                                "record": entry},
                               method="BEFORE_WRITE")
        if error:
            return (f"the wallet gate could not be consulted ({error}), so the "
                    f"gift card was not charged")
        if isinstance(verdict, dict) and verdict.get("error"):
            return _text(verdict.get("error")) or "the wallet gate refused the charge"
        return ""

    # THE CLAIM ON THE BALANCE. object_wallet.append_debit stamps the next
    # number in this wallet's spend sequence from the rows compose() summed;
    # wallet_entries declares (wallet_id, spend_seq) unique, checked inside
    # the write lock. Two checkouts that summed the same rows propose the
    # same number and only one lands; the other re-reads and sees the first
    # one's debit. That is what makes "the card can afford this" hold under a
    # race, which the gate cannot: it runs before the lock, so two debits
    # both passed it and a 1000 card paid for two 1000 orders.
    # The payment this charge records, and the entry that would reverse it,
    # are asked of the caller's require rules before the card is charged:
    # a refusal after the charge would leave money taken and unrecorded.
    if not (access.within_requires("create", "payments", {
                "invoice_id": invoice_id, "method": "other", "status": "received",
                "reference": f"wallets/{wallet_id}", "owner_id": owner_id})
            and access.within_requires("create", "wallet_entries", {
                "wallet_id": wallet_id, "kind": "adjustment",
                "reference": f"orders/{order_id}",
                "generated_from": f"checkout_reversal/{order_id}",
                "owner_id": _text(wallet.get("owner_id")) or owner_id})):
        raise object_records.RowRefusedError(
            "A required condition refuses the payment this gift card would record; "
            "it was not charged.")
    try:
        stored = object_wallet.append_debit(wallet_id, compose, base_dir=base,
                                            actor=ACTOR, gate=gate)
    except object_wallet.Refused as refused:
        return 0, refused.message
    except object_wallet.Unreadable as exc:
        return 0, (f"the gift card's balance cannot be read right now "
                   f"({str(exc)[:100]}), so it was not charged")
    except object_wallet.AlreadyWritten:
        # The marker: this order has already charged the card.
        return 0, ("this order has already charged the gift card; it was "
                   "not charged again")
    except object_wallet.Contended:
        return 0, ("the gift card is being spent by other checkouts right now, "
                   "so it was not charged; the whole bill is still owed")
    except Exception as exc:
        return 0, f"the gift card could not be charged: {str(exc)[:120]}"
    amount = -_int(stored.get("amount_minor"))
    amount_cents = amount

    try:
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        object_records.create_collection_record(
            "payments",
            {
                "id": object_ids.new_uuid4(),
                "invoice_id": invoice_id,
                "amount_cents": str(int(amount_cents)),
                # `other` because payments.method has no wallet entry and
                # app-payments' enum is not this slice's to widen. The
                # reference names the wallet, so what this was is findable
                # rather than merely labelled.
                "method": "other",
                "received_on": today,
                "reference": f"wallets/{wallet_id}",
                "status": "received",
                "notes": (f"Gift card {_text(wallet.get('code'))} redeemed by "
                          f"{ACTOR} [orders/{order_id}]"),
                "owner_id": owner_id,
            },
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "payments"))
    except Exception as exc:
        # Put the money back. A compensating entry, never an edit: the
        # ledger is append-only and a mistaken charge is corrected by a
        # record that says so. No row check: it gives back exactly the
        # debit this request wrote, and a refusal here would leave the card
        # charged with no payment and skip the "needs a human" answer below.
        # Any failure at all to write it takes that answer.
        try:
            # access: rollback of this request's own write: stored
            object_records.create_collection_record(
                "wallet_entries",
                {"id": object_ids.new_uuid4(),
                 "wallet_id": _text(stored.get("wallet_id")) or wallet_id,
                 "amount_minor": str(-_int(stored.get("amount_minor"))),
                 "kind": "adjustment",
                 "description": ("Reversed: the payment against this order "
                                 "could not be recorded"),
                 "reference": f"orders/{order_id}",
                 "generated_from": f"checkout_reversal/{order_id}",
                 # A credit gives back; it claims nothing, so it takes no
                 # spend_seq (blank is exempt from the constraint).
                 "owner_id": _text(wallet.get("owner_id")) or owner_id},
                base_dir=base, actor=ACTOR)
        except Exception:
            return int(amount_cents), (
                f"the gift card was charged but the payment could not be "
                f"recorded ({str(exc)[:100]}) AND the charge could not be "
                f"reversed -- this wallet is short and needs a human")
        if isinstance(exc, object_access.MUST_ESCAPE):
            raise exc   # the charge was reversed above; the refusal is not swallowed
        return 0, (f"the payment could not be recorded "
                   f"({str(exc)[:120]}); the gift card was charged and the "
                   f"charge has been reversed")

    if amount < wanted:
        return amount, (f"only {amount} was left on the gift card when it was "
                        f"charged, so {wanted - amount} more is owed")
    return int(amount_cents), ""


def _record_backorders(base, lines, order_id, line_ids, email, today, cart, *, access):
    """A row per line the shop agreed to owe. Returns what it wrote.

    Best-effort by construction: the sale has already happened by the time
    this runs, and a backorders collection that is absent (a shop still on
    app-catalog 0.6) must cost the warehouse a queue entry rather than
    cost the shopper their order.
    """
    if not lines:
        return []
    written = []
    for line in lines:
        row_id = object_ids.new_uuid4()
        try:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            object_records.create_collection_record(
                "backorders",
                {"id": row_id,
                 "product_id": line["product_id"],
                 "kind": "backorder",
                 "order_id": order_id,
                 "order_line_id": line_ids.get(line["cart_item_id"], ""),
                 # What was SHORT, not what was ordered: the rest of the
                 # line is ordinary stock that goes out today.
                 "quantity": _text(line.get("short_by")),
                 "customer_email": email,
                 "status": "open",
                 "requested_on": today,
                 "owner_id": _text(cart.get("owner_id"))},
                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "backorders"))
        except object_access.MUST_ESCAPE:
            raise   # asked up front (the checkout's pre-check); never swallowed
        except Exception:
            continue
        written.append({"backorder_id": row_id,
                        "product_id": line["product_id"],
                        "description": _text(line.get("description")),
                        "short_by": _text(line.get("short_by"))})
    return written


def _record_notify_interest(base, lines, products, email, today, cart, *, access):
    """Who wanted what the shop just refused to sell them.

    Written on the REFUSAL path, which is the only moment this fact
    exists. Refusing while remembering beats refusing and forgetting,
    which is what the shop did before and what loses the same customer
    twice.

    Needs an address: a record of interest with no way to reach the
    interested party is a record of nothing, so a checkout with no email
    writes none and the response says so by simply not listing any.

    Idempotent on (product, email) while a row is still open, so a shopper
    who presses the button five times is one person waiting, not five.
    """
    if not lines or not email:
        return []
    wanted = {(line["product_id"], email.lower()) for line in lines}
    existing = _evidence(
        base, "backorders",
        lambda row: (_text(row.get("product_id")),
                     _text(row.get("customer_email")).lower()) in wanted, access=access)
    if existing is None:
        return []
    already = {(_text(row.get("product_id")),
                _text(row.get("customer_email")).lower())
               for row in existing
               if _text(row.get("kind")) == "notify"
               and _text(row.get("status")) == "open"}

    written = []
    for line in lines:
        key = (line["product_id"], email.lower())
        if key in already:
            continue
        already.add(key)
        row_id = object_ids.new_uuid4()
        try:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            object_records.create_collection_record(
                "backorders",
                {"id": row_id,
                 "product_id": line["product_id"],
                 "kind": "notify",
                 # No order: nothing was sold, which is the whole
                 # distinction between this row and a backorder.
                 "order_id": "",
                 "quantity": _text(line.get("short_by")),
                 "customer_email": email,
                 "status": "open",
                 "requested_on": today,
                 "owner_id": _text(cart.get("owner_id"))},
                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "backorders"))
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            continue
        written.append({"backorder_id": row_id,
                        "product_id": line["product_id"],
                        "description": _text(line.get("description"))})
    return written


def _slot_refusal(pickup):
    """The pickup half of a 409, shaped so a storefront can render the next
    free time as a button rather than parsing it back out of a sentence."""
    payload = {"pickup_problems": pickup["problems"]}
    free = pickup.get("next_free")
    if free is not None:
        payload["next_free_slot"] = {
            "id": free["id"],
            "starts_at": _text(free.get("starts_at")),
            "ends_at": _text(free.get("ends_at")),
            "places_left": max(0, _int(free.get("capacity"), 0)
                               - _int(free.get("orders_taken"), 0)),
        }
    return payload


def _already_checked_out(base, cart, *, access):
    """The answer for a cart that already became (or is becoming) an order.

    One cart, one order, however many times a browser retries -- and the
    same pay link back each time, because a shopper who double-clicked
    still needs the door, not a second bill. A cart claimed by a submit
    that is still writing its order gets the same answer, without the
    links if they do not exist yet.
    """
    order_id = _claim_of(cart)
    duplicate = {"ok": True, "duplicate": True, "order_id": order_id,
                 "note": "this basket has already been checked out"}
    if _text(cart.get("status")) == "open":
        duplicate["note"] = ("this basket is being checked out by another "
                             "request; its order is " + order_id)
    pay_path = _pay_path_for_order(base, order_id, access=access)
    if pay_path:
        duplicate["pay_path"] = pay_path
    track_path = _track_path_for_order(base, order_id, access=access)
    if track_path:
        duplicate["track_path"] = track_path
    return duplicate


def _claim_of(cart):
    """The order a cart became, or the one a submit is writing for it."""
    return (_text(cart.get("checked_out_order_id"))
            or _text(cart.get("checkout_claim")))


def _latest_claimed(carts, token):
    """The cart a retried submit on this token is about, or None.

    A token outlives its first cart: action_cart opens a NEW cart for a
    token whose cart was checked out, so a shopper who buys, keeps browsing
    and buys again holds two carts on one token. This used to answer with
    the FIRST cart on the token that carried a claim -- the older purchase
    -- so the retry of a second checkout (or a click overlapping it) was
    shown, and sent to pay, the order before. A cart still being checked
    out (open, claimed) is the one the browser is on; otherwise the newest
    settled one, by created_at and then by position in the file, which is
    the order the carts were opened in.
    """
    mine = [(index, cart) for index, cart in enumerate(carts)
            if _text(cart.get("session_token")) == token and _claim_of(cart)]
    in_flight = [pair for pair in mine if _text(pair[1].get("status")) == "open"]
    pool = in_flight or mine
    if not pool:
        return None
    return max(pool, key=lambda pair: (_text(pair[1].get("created_at")), pair[0]))[1]


def _claim_the_cart(base, cart, order_id, *, access):
    """Claim the cart for this order BEFORE the order exists, as a
    compare-and-set. Returns (claimed_cart, None) or (None, answer).

    The stamp used to be the last write, after the order, its lines, the
    redemption and the invoice, and it carried no expected_rev -- so a
    second submit that read the cart while the first was still writing saw
    an open basket and raised a second order and a second invoice (a
    double-click inside that window billed the customer twice). Now the
    first thing written is the claim, and only the submit whose claim lands
    writes anything; the loser is answered with the winner's order.

    The claim is its own field, carts.checkout_claim, because
    checked_out_order_id is a relation and cannot name an order that has
    not been written yet; and the status does not move here because
    checked_out is terminal, while a claim has to be releasable if the
    order then cannot be written (_release_the_cart). The status and
    checked_out_order_id are stamped at the end, as before.
    """
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        fresh = object_records.get_collection_record("carts", cart["id"], base_dir=base)
    except Exception as exc:
        return None, {"status": 503,
                      "error": f"The basket cannot be read right now ({str(exc)[:120]}); "
                               f"nothing was ordered. Try again in a moment."}
    # The claim is the idempotency check: a basket that has become hidden
    # from the caller refuses rather than reading as unclaimed.
    access.refuse_if_fenced("carts", [fresh])
    if _claim_of(fresh) or _text(fresh.get("status")) != "open":
        return None, _already_checked_out(base, fresh, access=access)
    try:
        # preserve_read_only: checkout_claim is read_only so no API client
        # can claim (or unclaim) a basket; this is the writer that does.
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        claimed = object_records.update_collection_record(
            "carts", cart["id"], {"checkout_claim": order_id},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(fresh), row_check=access.row_check("update", "carts"))
    except object_records.VersionConflictError:
        try:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            fresh = access.fenced_row("carts", object_records.get_collection_record("carts", cart["id"],
                                                         base_dir=base))
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            fresh = {}
        if _claim_of(fresh):
            return None, _already_checked_out(base, fresh, access=access)
        return None, {"status": 409,
                      "error": "The basket changed while it was being checked "
                               "out. Check it and submit again."}
    return claimed, None


def _release_the_cart(base, claimed, order_id, *, access):
    """Take a claim back when its order could not be written, so the
    shopper can submit again rather than holding a basket that points at
    an order that does not exist. Only our own claim, and only if nobody
    has changed the cart since; anything else is left for a human."""
    try:
        # access: claim clear (same row and field this request claimed)
        current = object_records.get_collection_record("carts", claimed["id"], base_dir=base)
        if (_text(current.get("checkout_claim")) != order_id
                or _text(current.get("checked_out_order_id"))):
            return
        # access: claim clear (same row and field this request claimed)
        object_records.update_collection_record(
            "carts", claimed["id"], {"checkout_claim": ""},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(current))
    except Exception:
        pass


def _undo_the_order(base, claimed, order_id, line_ids, *, access):
    """Take back an order whose hold was refused, before anything else was
    written for it.

    Deleted rather than cancelled: nobody was told it exists, it has no
    invoice and no pay link, and a cancelled order would sit in the back
    office as a sale that never happened. The cart's claim is released so
    the shopper can change the basket and submit again. Best-effort, and
    each step on its own: a line that will not delete must not keep the
    cart claimed for good.
    """
    for line_id in line_ids:
        try:
            # access: rollback: line_id was created by this request
            object_records.delete_collection_record(
                "order_lines", line_id, base_dir=base, actor=ACTOR)
        except Exception:
            pass
    try:
        # access: rollback: order_id was created by this request
        object_records.delete_collection_record("orders", order_id,
                                                base_dir=base, actor=ACTOR)
    except Exception:
        pass
    _release_the_cart(base, claimed, order_id, access=access)


def _lost_the_race(base, items, products, exc):
    """The answer when the locked check refused a line: the same 409 the
    gate gives, read again now that the other order's lines are on file,
    so the shopper is told what is left rather than that something went
    wrong."""
    status = getattr(exc, "status", 409)
    if status == 503 or not isinstance(exc, object_records.CheckRefusedError):
        return {"status": 503,
                "error": (f"This order could not be placed right now ({str(exc)[:160]}). "
                          f"Nothing was ordered; try again in a moment.")}
    try:
        levels, tracked = _on_hand(base, products)
        blockers = object_cart.checkout_blockers(items, products, levels,
                                                 tracked=tracked)
        unavailable, inactive = blockers["unavailable"], blockers["inactive"]
    except Exception:
        unavailable, inactive = [], []
    return {"status": 409,
            "error": "Some items cannot be ordered right now.",
            "unavailable": unavailable, "inactive": inactive,
            "reserve_error": str(exc)[:300]}


def _held_until(base, pickup, slot):
    """When an unpaid hold on this order lapses (object_pickup.hold_lapsed),
    as the shop's wall clock, or "" when it does not."""
    if pickup.get("pay_at_pickup") and slot is not None:
        ends = _moment(slot.get("ends_at")) or _moment(slot.get("starts_at"))
        if ends is None:
            return ""
        grace = object_pickup.grace_minutes(_setting(base, "pickup.grace_minutes", ""))
        return (ends + timedelta(minutes=grace)).isoformat(timespec="minutes")
    minutes = object_pickup.hold_minutes(_setting(base, "pickup.hold_minutes", ""))
    if minutes <= 0:
        return ""
    return (datetime.now() + timedelta(minutes=minutes)).isoformat(timespec="minutes")


def _count_the_slot(base, slot_id, *, access):
    """orders_taken + 1, as a compare-and-set. Returns "" or an error.

    It used to read, add one and write with no expected_rev, so two orders
    booking one window at the same moment both wrote the same number and
    the slot showed one order where it held two -- the count exists so a
    shop can SEE an oversell, and a lost update hides exactly that. Now a
    write that finds the row changed since it read it reads again and adds
    one to what is there. Still deliberately NOT clamped to capacity (see
    the module docstring): the count says what happened.
    """
    for _ in range(SLOT_COUNT_ATTEMPTS):
        try:
            # access: gate evidence (unfenced; refuses if any row is fenced)
            current = object_records.get_collection_record(
                "pickup_slots", slot_id, base_dir=base)
            # The count is added to, so it is read whole; a slot hidden
            # from the caller refuses.
            access.refuse_if_fenced("pickup_slots", [current])
            # access: storefront catalog: products and pickup slots are shown to shoppers, by design
            object_records.update_collection_record(
                "pickup_slots", slot_id,
                {"orders_taken": str(_int(current.get("orders_taken"), 0) + 1)},
                base_dir=base, actor=ACTOR,
                expected_rev=object_records.compute_record_rev(current), row_check=access.row_check("update", "pickup_slots"))
            return ""
        except object_records.VersionConflictError:
            continue
        except object_access.MUST_ESCAPE:
            raise
        except Exception as exc:
            return f"the collection slot's count could not be updated: {str(exc)[:120]}"
    return ("the collection slot's count could not be updated: it kept "
            "changing under this write")


SLOT_COUNT_ATTEMPTS = 20


def POST(request):
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    base = _base_dir()
    token = _text(request.get("session_token"))
    if not token:
        return {"status": 400, "error": "session_token is required"}
    if not _in_process(request) and object_cart.session_token_problem(token):
        # A short or hand-made token is one somebody could guess, and a
        # guessed token on a checked-out basket would be answered with that
        # order's pay and tracking links (_already_checked_out). The shop
        # mints the token (action_cart); nothing it minted fails this.
        return {"status": 404, "error": "No open basket for this session.",
                "code": "unknown_session_token"}

    try:
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        carts = access.fenced("carts", object_records.read_collection_records("carts", base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return {"ok": True, "skipped": "shop not installed (carts absent)"}

    # An open cart that carries a checkout_claim has been CLAIMED by a
    # submit that is writing its order right now (see _claim_the_cart): it
    # is answered as settled, never checked out again.
    cart = next((c for c in carts if _text(c.get("session_token")) == token
                 and _text(c.get("status")) == "open"
                 and not _claim_of(c)), None)
    if cart is None:
        settled = _latest_claimed(carts, token)
        if settled:
            return _already_checked_out(base, settled, access=access)
        return {"status": 404, "error": "No open basket for this session."}

    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        all_items = object_records.read_collection_records("cart_items", base_dir=base)
    except Exception:
        all_items = []
    items = [i for i in all_items if _text(i.get("cart_id")) == cart["id"]]
    # The basket's lines become the order and are what the stock, limit and
    # price checks are asked about: a line hidden from the caller refuses
    # the checkout rather than ordering part of the basket.
    access.refuse_if_fenced("cart_items", items)

    products = _products(base, {_text(i.get("product_id")) for i in items}, access=access)
    try:
        levels, tracked = _on_hand(base, products)
    except StockUnreadable as exc:
        return {"status": 503,
                "error": (f"The stock levels could not be read right now "
                          f"({exc}), so whether this basket can be filled is "
                          f"unknown. Nothing was ordered; try again in a "
                          f"moment.")}
    blockers = object_cart.checkout_blockers(items, products, levels, tracked=tracked)
    # Gathered HERE, beside the price and stock checks, and reported with
    # them below -- never on its own and never first. For a shipping order
    # this reads nothing and finds nothing; see _pickup_gate.
    pickup = _pickup_gate(base, request)

    if blockers["empty"]:
        return {"status": 400, "error": "There is nothing in this basket.",
                **(_slot_refusal(pickup) if pickup["problems"] else {})}

    if blockers["price_changes"] and not _truthy(request.get("confirm_prices")):
        return {"status": 409,
                "error": "Some prices changed while this basket was open.",
                "price_changes": blockers["price_changes"],
                "note": "Show both numbers and send confirm_prices=true once "
                        "the shopper has agreed to the current ones.",
                **(_slot_refusal(pickup) if pickup["problems"] else {})}

    # Prices confirmed: adopt the live ones so the order records what the
    # shopper actually agreed to, not the number they first saw. Moved
    # ABOVE the remaining refusals because the money gates below have to
    # judge a discount code's minimum spend against the basket the shopper
    # is actually agreeing to -- a code checked against a stale subtotal is
    # a code that passes here and fails on the invoice.
    if blockers["price_changes"] and _truthy(request.get("confirm_prices")):
        for item in items:
            product = products.get(_text(item.get("product_id")))
            if product:
                item["unit_price_cents"] = str(product.get("price_cents") or 0)
        # And the extras' live prices, where those are what moved.
        live_extras = {change["cart_item_id"]: change["now_cents"]
                       for change in blockers["price_changes"]
                       if change.get("kind") == "modifier"}
        for item in items:
            if _text(item.get("id")) in live_extras:
                item["modifier_cents"] = str(live_extras[_text(item.get("id"))])

    # Which extras each line carries, for the cook's note and the payer's
    # invoice line (see the module docstring).
    extras_of = {_text(item.get("id")): object_cart.chosen_modifiers(item.get("modifiers"))
                 for item in items}

    # The server's date unless an in-process caller pins one: `today`
    # decides whether a promotion is in force (see the module docstring).
    today = ((_text(request.get("today")) if _in_process(request) else "")
             or date.today().isoformat())
    charges = _tax_and_shipping_settings(base)
    email = _text(request.get("customer_email"))
    # The sale before any code or card touches it. The promotion's minimum
    # spend is judged on GOODS -- the number a shopper can see on the
    # basket page and check for themselves -- and the free-postage
    # threshold on the same pre-discount subtotal, so "free over $50" means
    # what the banner says rather than what a code left behind.
    quoted = object_cart.checkout_totals(items, **charges)
    promo = _promotion_gate(base, request, quoted["subtotal_cents"],
                            quoted["shipping_cents"], today)
    card = _gift_card_gate(base, request)
    money_problems = promo["problems"] + card["problems"]

    if (blockers["inactive"] or blockers["unavailable"] or pickup["problems"]
            or money_problems):
        # One 409 carrying everything wrong with this checkout. The
        # sentence changes depending on what is actually broken, because
        # "some items cannot be ordered right now" over a perfectly good
        # basket whose only problem is a full 6pm slot is a message that
        # sends the shopper looking in the wrong place.
        #
        # The code and the card are refused HERE, beside the stock and the
        # slot, and never on their own: a shopper told their code expired,
        # who finds another and is then told an item is out of stock, is a
        # shopper who has left.
        items_wrong = bool(blockers["inactive"] or blockers["unavailable"])
        if items_wrong and pickup["problems"]:
            error = ("Some items cannot be ordered right now, and the "
                     "collection time is no longer available.")
        elif items_wrong:
            error = "Some items cannot be ordered right now."
        elif pickup["problems"]:
            error = " ".join(pickup["problems"])
        else:
            error = " ".join(money_problems)
        refusal = {"status": 409,
                   "error": error,
                   "unavailable": blockers["unavailable"],
                   "inactive": blockers["inactive"],
                   **(_slot_refusal(pickup) if pickup["problems"] else {})}
        if money_problems:
            # Both lists, separately, so a storefront can put each sentence
            # under the box it belongs to instead of next to the basket.
            refusal["money_problems"] = money_problems
            if promo["problems"]:
                refusal["promo_problems"] = promo["problems"]
            if card["problems"]:
                refusal["gift_card_problems"] = card["problems"]
        # Somebody wanted something the shop refused to sell them, and the
        # seller asked to be told about it (products.backorder_policy =
        # notify). Written on the REFUSAL path deliberately: this is the
        # only moment the interest exists, and forgetting it is how the
        # same customer is lost twice.
        #
        # Not on a PREVIEW, though. A preview is a look, and the rule that
        # a preview writes nothing has to hold on the refusal path too or
        # it does not hold at all -- a storefront that quotes the basket
        # before submitting it would otherwise file a waiting list entry
        # for everybody who glanced at an empty shelf.
        if not _truthy(request.get("preview")):
            recorded = _record_notify_interest(base, blockers["notify"],
                                               products, email, today, cart, access=access)
            if recorded:
                refusal["interest_recorded"] = recorded
        return refusal

    summary = object_cart.checkout_totals(
        items, **charges,
        # A price reduction: off the taxable base, before tax.
        discount_cents=promo["discount_cents"],
        discount_on=promo["applies_to"],
        # Tender: after tax, changing no price and no taxable base.
        credit_cents=card["available_cents"])

    if _truthy(request.get("preview")):
        # The whole breakdown, because a preview exists so somebody can
        # see what they are about to owe -- a subtotal alone would hide
        # exactly the two numbers this preview was extended to show.
        #
        # AND IT WRITES NOTHING. No redemption row, no wallet debit, no
        # payment, no backorder. A preview that burned a single-use code
        # or drained a gift card would be a shop charging people for
        # looking, and every write in this object is below this return
        # precisely so that stays true.
        quote = {"ok": True, "preview": True, "cart_id": cart["id"],
                 "subtotal_cents": summary["subtotal_cents"],
                 "shipping_cents": summary["shipping_cents"],
                 "shipping_free": summary["shipping_free"],
                 "discount_cents": summary["discount_cents"],
                 "tax_cents": summary["tax_cents"],
                 "total_cents": summary["total_cents"],
                 "credit_applied_cents": summary["credit_applied_cents"],
                 "amount_due_cents": summary["amount_due_cents"],
                 "lines": summary["lines"],
                 "price_changes": blockers["price_changes"]}
        if promo["code"]:
            quote["promo_code"] = promo["code"]
        if card["code"]:
            quote["gift_card_code"] = card["code"]
        if blockers["backordered"]:
            quote["backordered"] = blockers["backordered"]
        return quote

    if not email:
        return {"status": 400,
                "error": "An email address is needed to send the receipt to."}

    order_id = object_ids.new_uuid4()
    # The claim comes first and every write below is behind it: only the
    # submit whose compare-and-set lands raises an order (see
    # _claim_the_cart). Below every refusal and the preview, so a refused or
    # previewed basket is never claimed.
    claimed, answer = _claim_the_cart(base, cart, order_id, access=access)
    if answer is not None:
        return answer
    # The order's own capability token, minted HERE and not left to
    # system_order_portal_link, for exactly the reason the invoice's token
    # below is minted here: that handler is a reaction -- post-commit and
    # best-effort -- which is right for an order somebody will email about
    # later and useless to the shopper standing at the counter now. THIS
    # response is what has to carry the door, and the confirmation email
    # composed off the very next write needs a token that already exists.
    # The handler only mints when a token is absent, so one that already
    # exists is something it skips rather than fights over.
    track_token = secrets.token_urlsafe(32)
    order_row = {
        "id": order_id,
        "doc_type": "sale",
        "number": f"WEB-{order_id[:8].upper()}",
        "customer_name": _text(request.get("customer_name")) or email,
        "customer_email": email,
        "currency": _text(cart.get("currency")) or "USD",
        "status": "draft",
        "order_date": today,
        # Subtotal is goods, per the schema's own definition (the sum of
        # the order's lines). Postage is not a line of this order, so it
        # cannot be in its subtotal -- it is in the total, which is what
        # the buyer owes.
        "subtotal_cents": str(summary["subtotal_cents"]),
        "tax_cents": str(summary["tax_cents"]),
        "total_cents": str(summary["total_cents"]),
        "notes": f"Web checkout [carts/{cart['id']}]",
        "owner_id": _text(cart.get("owner_id")),
    }
    if summary["shipping_cents"] and _has_field(base, "orders", "shipping_cents"):
        order_row["shipping_cents"] = str(summary["shipping_cents"])
    # The basket discount, on the order beside the postage (orders v14), so
    # order_totals' total -- subtotal - discount + shipping + tax -- is what
    # the buyer owes rather than the goods plus tax (finding M2).
    if summary["discount_cents"] and _has_field(base, "orders", "discount_cents"):
        order_row["discount_cents"] = str(summary["discount_cents"])

    # Same schema-aware posture: a shop still on orders v4 has no
    # portal_token column, and writing one would be rejected -- which
    # would cost the shopper the ORDER, not just the link. On such a shop
    # the response simply carries no track_path, which is honest.
    tracks = _has_field(base, "orders", "portal_token")
    if tracks:
        order_row["portal_token"] = track_token

    # The two merchandising fields, on the order the moment orders declares
    # them -- see the module docstring. Same schema-aware posture as
    # shipping_cents above: a missing column costs the packer a note (which
    # the cart still holds and this response still reports), a rejected
    # write would cost the shopper their order.
    notes = {"customer_note": _text(request.get("customer_note")),
             "gift_message": _text(request.get("gift_message"))}
    carried_on_cart = []
    for field, value in notes.items():
        if not value:
            continue
        if _has_field(base, "orders", field):
            order_row[field] = value
        else:
            carried_on_cart.append(field)

    # How this order reaches the customer, and when we said it would be
    # ready. Same schema-aware posture as everything above: a shop still on
    # orders v6 has none of these columns, and writing one would cost the
    # shopper the ORDER rather than the timestamp.
    #
    # requested_at and promised_at are stamped SEPARATELY and deliberately
    # from different places. The promise is the slot's start -- the moment
    # the shop committed to, and the moment the customer will walk in. The
    # request is what they ASKED for, which is the same thing when they
    # simply picked a slot and is genuinely different when a storefront
    # passes the time they originally wanted and could not have. Collapsing
    # them would erase every "you wanted 6:00, we said 6:20", which is the
    # only evidence a shop ever gets that its 6pm is too small.
    slot = pickup["slot"]
    if pickup["method"] and _has_field(base, "orders", "fulfillment_method"):
        order_row["fulfillment_method"] = pickup["method"]
    if slot is not None:
        promised = _text(slot.get("starts_at"))
        requested = _text(request.get("requested_at")) or promised
        if _has_field(base, "orders", "promised_at"):
            order_row["promised_at"] = promised
        if _has_field(base, "orders", "requested_at"):
            order_row["requested_at"] = requested
        # Which window this order took, in the one place this repo puts
        # provenance that has no column of its own -- the same marker
        # pattern the invoice below and app-billing's runner both use.
        # orders needs no pickup_slot_id field for it: promised_at already
        # answers "when", and a second copy of the link would be one more
        # thing that can disagree with the slot's own count.
        order_row["notes"] = (f"{order_row['notes']} "
                              f"[pickup_slots/{slot['id']}]")

    # THE ORDER RESERVES. Every online order holds what it ordered from
    # this moment (object_reservations): its lines are the hold, and the
    # locked check on order_lines refuses a line the shelf cannot cover.
    # Same schema-aware posture as above -- an app-orders without the
    # column reserves nothing, exactly as before.
    if _has_field(base, "orders", "reserves_stock"):
        order_row["reserves_stock"] = "true"
    if pickup["pay_at_pickup"] and _has_field(base, "orders", "pay_at_pickup"):
        order_row["pay_at_pickup"] = "true"

    # Every row this checkout will write is asked of the caller's require
    # rules BEFORE the first is written. Each write below checks its final
    # row again (row_check), and a refusal there escapes rather than being
    # swallowed; asked here, a refused checkout is refused whole, with the
    # claim released and nothing else written.
    owner = _text(cart.get("owner_id"))
    planned = [("create", "orders", order_row)]
    planned += [("create", "order_lines", {"order_id": order_id, "product_id": line["product_id"],
                                           "owner_id": owner})
                for line in summary["lines"]]
    if promo["promo"] and summary["discount_cents"]:
        planned.append(("create", "promotion_redemptions",
                        {"order_id": order_id, "customer_email": email, "owner_id": owner}))
    planned += [("create", "backorders", {"product_id": line["product_id"], "kind": "backorder",
                                          "order_id": order_id, "customer_email": email,
                                          "status": "open", "owner_id": owner})
                for line in blockers["backordered"]]
    planned.append(("update", "carts", {**claimed, "status": "checked_out",
                                        "checked_out_order_id": order_id,
                                        "customer_email": email}))
    planned.append(("create", "invoices", {"source_order_id": order_id, "status": "sent",
                                           "customer_email": email, "owner_id": owner}))
    planned.append(("create", "invoice_lines", {"owner_id": owner}))
    planned.append(("update", "orders", {**order_row, "invoice_id": "pending"}))
    if slot is not None:
        planned.append(("update", "pickup_slots", slot))
    if not all(access.within_requires(action, collection, row)
               for action, collection, row in planned):
        _release_the_cart(base, claimed, order_id, access=access)
        return {"status": 403, "error": ("A required condition refuses a record this checkout "
                                         "would write. Nothing was ordered.")}

    # portal_token is schema read_only so no client can choose its own; a
    # server-side writer passes preserve_read_only, which is exactly the
    # narrow escape hatch that flag exists for -- the same call the
    # invoice create below already makes.
    try:
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        object_records.create_collection_record(
            "orders", order_row, base_dir=base, actor=ACTOR,
            preserve_read_only=True, row_check=access.row_check("create", "orders"))
    except Exception:
        # No order exists, so the claim must not stand: a basket pointing
        # at an order that was never written would answer every retry with
        # "already checked out" and sell nothing.
        _release_the_cart(base, claimed, order_id, access=access)
        raise

    # The redemption, with the TERMS STAMPED ON IT -- written right after the
    # order row and BEFORE its lines, the invoice or any stock effect,
    # because it is where the code's caps are decided. The gate above is a
    # read, so any number of concurrent shoppers pass it; the cap and the
    # per-customer limit are a schema locked check inside this write's lock
    # (app-promotions hook_promotion_redemptions), so exactly the allowed
    # number of redemptions land. The redemption cannot come first (it
    # relates to the order, which must exist), so a refusal here takes back
    # the bare draft order, which has nothing hanging off it yet, and
    # releases the basket's claim: the shopper is told, nothing is billed.
    # Any OTHER failure to record is forgiving as before: a code that
    # cannot be recorded must not cost the shopper the order -- the
    # discount is already in the totals and a missing row undercounts.
    redemption_id = ""
    redemption_error = ""
    if promo["promo"] and summary["discount_cents"]:
        redemption_id = object_ids.new_uuid4()
        try:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            object_records.create_collection_record(
                "promotion_redemptions",
                {
                    "id": redemption_id,
                    # Everything object_promotions.terms() hands back is
                    # the promotion AS IT WAS: kind, value, minimum and
                    # stacking. Editing the promotion next month therefore
                    # changes what the next shopper gets and restates
                    # nothing anybody has already been given (doctrine #1).
                    **object_promotions.terms(promo["promo"]),
                    "order_id": order_id,
                    "customer_email": email,
                    # The money that actually came off, recorded rather
                    # than rederivable: a number recomputed later from
                    # terms that have since moved is exactly the drift the
                    # stamp exists to prevent.
                    "discount_cents": str(summary["discount_cents"]),
                    "redeemed_at": datetime.now().isoformat(timespec="seconds"),
                    "owner_id": _text(cart.get("owner_id")),
                },
                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "promotion_redemptions"))
        except object_records.CheckRefusedError as exc:
            try:
                # access: rollback: order_id was created by this request
                object_records.delete_collection_record(
                    "orders", order_id, base_dir=base, actor=ACTOR)
            except Exception:
                pass
            _release_the_cart(base, claimed, order_id, access=access)
            sentence = str(exc)
            return {"status": exc.status if exc.status in (409, 503) else 409,
                    "error": sentence, "money_problems": [sentence],
                    "promo_problems": [sentence]}
        except object_access.MUST_ESCAPE:
            # A refusal is not a redemption that merely failed to record:
            # the bare draft order is taken back and the refusal escapes.
            _undo_the_order(base, claimed, order_id, [], access=access)
            raise
        except Exception as exc:
            redemption_id = ""
            redemption_error = str(exc)[:200]

    # The per-line instruction and its delta, carried straight through --
    # see the module docstring. Same schema-aware posture as everything
    # else here: an app-orders that predates the columns costs the cook a
    # note, a rejected write would cost the shopper the order.
    line_extras = [field for field in ("line_note", "modifier_cents")
                   if _has_field(base, "order_lines", field)]
    # Which lines the shop agreed to owe rather than to hand over today.
    # The MARK belongs on the order line, because the picker and the packer
    # read the order and a fact that lives only on a basket is a fact the
    # warehouse never sees -- but order_lines does not declare the column
    # yet (app-orders is not this slice's to change), so the same
    # schema-aware posture every other field here uses applies: it is
    # written the day it exists, and until then the backorders ROW below
    # carries it. See the module docstring's KNOWN GAP.
    backordered_items = {row["cart_item_id"]: row
                         for row in blockers["backordered"]}
    marks_backorders = _has_field(base, "order_lines", "backordered")
    line_ids = {}
    for line in summary["lines"]:
        order_line = {
            "id": object_ids.new_uuid4(),
            "order_id": order_id,
            "product_id": line["product_id"],
            "description": line["description"],
            "quantity": line["quantity"],
            "unit_price_cents": str(line["unit_price_cents"]),
            "line_total_cents": str(line["line_total_cents"]),
            "owner_id": _text(cart.get("owner_id")),
        }
        if "line_note" in line_extras:
            order_line["line_note"] = _kitchen_note(
                line, extras_of.get(line["cart_item_id"]))
        if "modifier_cents" in line_extras:
            order_line["modifier_cents"] = str(line.get("modifier_cents") or 0)
        if marks_backorders and line["cart_item_id"] in backordered_items:
            order_line["backordered"] = "true"
        try:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            object_records.create_collection_record(
                "order_lines", order_line, base_dir=base, actor=ACTOR, row_check=access.row_check("create", "order_lines"))
        except Exception as exc:
            # The hold was refused inside the lock (or the line could not
            # be written at all): another checkout took the goods between
            # the gate's read and this write. Nothing below has happened
            # yet -- no invoice, no redemption, no card, no slot -- so the
            # order is taken back whole and the shopper is told, exactly
            # as if the gate had seen it.
            _undo_the_order(base, claimed, order_id, list(line_ids.values()), access=access)
            if isinstance(exc, object_access.MUST_ESCAPE):
                raise   # taken back whole above; the refusal is not swallowed
            return _lost_the_race(base, items, products, exc)
        line_ids[line["cart_item_id"]] = order_line["id"]

    # The backorders themselves, once the order exists to point at. Written
    # here rather than beside the blockers because a row naming an order id
    # that was never created would be a queue full of ghosts.
    backordered = _record_backorders(base, blockers["backordered"], order_id,
                                     line_ids, email, today, cart, access=access)

    # The cart was CLAIMED for this order before anything was written (see
    # _claim_the_cart); this stamp finishes the job -- the terminal status
    # and what the shopper typed.
    stamp = {"status": "checked_out", "checked_out_order_id": order_id,
             "customer_email": email,
             "customer_name": _text(request.get("customer_name"))}
    # Always on the cart, whether or not orders took them: this is where
    # the shopper typed them, and it is the only copy that survives a shop
    # whose orders schema has not caught up yet.
    stamp.update({field: value for field, value in notes.items() if value})
    # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
    object_records.update_collection_record(
        "carts", cart["id"], stamp, base_dir=base, actor=ACTOR, row_check=access.row_check("update", "carts"))

    # The window's own count, incremented once the order exists. Two
    # shoppers racing for the last place can still both WIN -- the gate
    # above is a read, and that is the documented, accepted race (see the
    # module docstring) -- but neither increment is lost any more: the
    # write is a compare-and-set that re-reads on conflict, so two orders
    # leave the count two higher (_count_the_slot). Deliberately NOT
    # clamped to capacity: clamping would make an oversell invisible, and
    # the whole reason this number is stored on the row is so a shop can
    # SEE that it happened and ring somebody. A slot that cannot be counted
    # never costs a shopper the order they have already placed; it is
    # reported in the response instead of swallowed.
    slot_error = _count_the_slot(base, slot["id"], access=access) if slot is not None else ""

    # From here on the sale is already made. Everything below is wrapped so
    # that an invoicing problem costs the shopper a pay link, not the order
    # they just placed -- see the module docstring.
    invoice_id = ""
    pay_path = ""
    invoice_error = ""
    try:
        invoice_id = object_ids.new_uuid4()
        due_days = _int(_setting(base, "billing.invoice_due_days", DEFAULT_DUE_DAYS),
                        DEFAULT_DUE_DAYS)
        # The token is minted HERE rather than left to
        # system_invoice_portal_link. That handler is a reaction --
        # post-commit and best-effort -- which is right for an invoice that
        # will be emailed, and useless to a shopper standing at the counter
        # now: THIS response is what has to carry the door. The handler only
        # mints when a token is absent, so a token that already exists is
        # something it tolerates rather than fights over.
        token = secrets.token_urlsafe(24)
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        object_records.create_collection_record(
            "invoices",
            {
                "id": invoice_id,
                # Same number as the order: one human reference for the
                # whole sale, so "WEB-1A2B3C4D" means one thing to the
                # shopper, the packer and the bookkeeper alike.
                "number": f"WEB-{order_id[:8].upper()}",
                "customer_name": _text(request.get("customer_name")) or email,
                "customer_email": email,
                "currency": _text(cart.get("currency")) or "USD",
                "status": "sent",
                "issue_date": today,
                "due_date": (date.fromisoformat(today)
                             + timedelta(days=due_days)).isoformat(),
                # The invoice's subtotal IS the sum of its own lines --
                # goods plus the postage line below -- and its total is
                # that plus tax. Exactly the arithmetic the schema
                # describes, so invoice_totals restating it one day finds
                # the same numbers rather than an argument.
                "subtotal_cents": str(summary["subtotal_cents"]
                                      + summary["shipping_cents"]
                                      - summary["discount_cents"]),
                "tax_cents": str(summary["tax_cents"]),
                "total_cents": str(summary["total_cents"]),
                # Provenance in notes, the house pattern: invoices carry no
                # generated_from column, so the marker goes where it can be
                # found again by anyone asking where this bill came from.
                "notes": f"Generated by {ACTOR} [orders/{order_id}]",
                "source_order_id": order_id,
                "portal_token": token,
                "owner_id": _text(cart.get("owner_id")),
            },
            # portal_token is schema read_only so no client can choose its
            # own; a server-side writer passes preserve_read_only, which is
            # exactly the narrow escape hatch that flag exists for.
            base_dir=base, actor=ACTOR, preserve_read_only=True, row_check=access.row_check("create", "invoices"))

        # Every line is built first and written after, because each taxable
        # line is STAMPED with the rate and its share of the tax (decision
        # 2, 2026-11-30): the tax is computed once over the taxable sale
        # (object_cart.checkout_totals, one rate, rounded half-up) and
        # shared out by object_lines.allocate_tax -- the odd cent to the
        # line with the largest remainder -- so the lines add up to the
        # invoice and a void, a refund or a credit note can take back
        # exactly what one line carried, at the rate it was sold at.
        rate = charges["tax_rate_bps"]
        invoice_lines = []
        for line in summary["lines"]:
            # The invoice line's unit price is the EFFECTIVE one -- the
            # catalogue price plus the line's modifier -- so the invoice
            # stays an ordinary quantity x price document that adds up
            # when anybody multiplies it out. The NOTE is not on the
            # invoice at all: it is an instruction to the kitchen, not a
            # term of the sale.
            modifier = int(line.get("modifier_cents") or 0)
            invoice_line = {
                "id": object_ids.new_uuid4(),
                "invoice_id": invoice_id,
                "description": _invoice_description(
                    line, extras_of.get(line["cart_item_id"]) or ()),
                "quantity": line["quantity"],
                "unit_price_cents": str(line["unit_price_cents"] + modifier),
                "line_total_cents": str(line["line_total_cents"]),
                "owner_id": _text(cart.get("owner_id")),
            }
            if rate:
                invoice_line["tax_rate_bps"] = str(rate)
            # The order line this bills. Without it the two documents of
            # one sale were linked only by a matching description, so a
            # void or a correction on one could not find the other and
            # they drifted (Corner Cup: a soup edited into a salad on the
            # order and, separately, on the invoice). read_only: no client
            # sets it, this writer does.
            if line_ids.get(line["cart_item_id"]) and _has_field(
                    base, "invoice_lines", "order_line_id"):
                invoice_line["order_line_id"] = line_ids[line["cart_item_id"]]
            invoice_lines.append(invoice_line)

        if summary["shipping_cents"]:
            # Postage as its own line, only when there is postage to
            # charge: a shop that does not post things must not grow a
            # "Shipping 0.00" row on every bill. Where postage is taxable
            # the line says so -- somebody auditing "was delivery taxed?"
            # finds the answer on the line.
            shipping_line = {
                "id": object_ids.new_uuid4(),
                "invoice_id": invoice_id,
                "description": "Shipping",
                "quantity": "1",
                "unit_price_cents": str(summary["shipping_cents"]),
                "line_total_cents": str(summary["shipping_cents"]),
                "owner_id": _text(cart.get("owner_id")),
            }
            if charges["tax_shipping"] and rate:
                shipping_line["tax_rate_bps"] = str(rate)
            invoice_lines.append(shipping_line)

        if summary["discount_cents"]:
            # THE DISCOUNT IS A LINE, and it is negative. Not a field
            # beside the total, and not silently baked into the goods
            # prices: the invoice's subtotal stays the sum of its own
            # lines, so anybody -- a customer, an accountant -- adds the
            # rows up and gets the number printed at the bottom. It
            # carries the rate of what it discounts (the goods, or taxable
            # postage), because a discount comes off the taxable base.
            #
            # It names the CODE, because "Discount -6.00" invites the
            # phone call that "Discount (SPRING20) -6.00" answers.
            discount_line = {
                "id": object_ids.new_uuid4(),
                "invoice_id": invoice_id,
                "description": (f"Discount ({promo['code']})"
                                if promo["code"] else "Discount"),
                "quantity": "1",
                "unit_price_cents": str(-summary["discount_cents"]),
                "line_total_cents": str(-summary["discount_cents"]),
                "owner_id": _text(cart.get("owner_id")),
            }
            taxed = (summary["discount_on"] != "shipping") or charges["tax_shipping"]
            if rate and taxed:
                discount_line["tax_rate_bps"] = str(rate)
            invoice_lines.append(discount_line)

        shares = object_lines.allocate_tax(invoice_lines)
        if sum(shares) == summary["tax_cents"]:
            for invoice_line, share in zip(invoice_lines, shares):
                if invoice_line.get("tax_rate_bps"):
                    invoice_line["line_tax_cents"] = str(share)
        else:
            # Cannot happen with one rate (the group's single rounding IS
            # the checkout's); if it ever does, the document's tax stands
            # and no line claims a share it cannot add up to.
            for invoice_line in invoice_lines:
                invoice_line.pop("tax_rate_bps", None)
        for invoice_line in invoice_lines:
            # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
            object_records.create_collection_record(
                "invoice_lines", invoice_line,
                base_dir=base, actor=ACTOR, preserve_read_only=True, row_check=access.row_check("create", "invoice_lines"))
        # The stamp is the join system_shop_fulfillment walks backwards:
        # a payment knows its invoice, and this is the only thing that says
        # which order that invoice was for.
        # access: guest checkout: the basket is found by its unguessable session_token; the order and its records are created for it
        object_records.update_collection_record(
            "orders", order_id, {"invoice_id": invoice_id},
            base_dir=base, actor=ACTOR, row_check=access.row_check("update", "orders"))
        pay_path = f"/pay/{token}"
    except object_access.MUST_ESCAPE:
        raise   # asked up front (the checkout's pre-check); never swallowed
    except Exception as exc:
        invoice_error = str(exc)[:200]

    # The card is spent LAST, and only against a bill that exists. Tender
    # applied to nothing is money taken off a customer for an invoice
    # nobody raised, so an invoicing failure above means the balance stays
    # where it is and the shopper is told why.
    card_applied = 0
    card_error = ""
    if card["wallet"] and summary["credit_applied_cents"] and invoice_id:
        card_applied, card_error = _spend_the_card(
            base, card["wallet"], summary["credit_applied_cents"],
            order_id=order_id, invoice_id=invoice_id, today=today,
            owner_id=_text(cart.get("owner_id")), access=access)
    if card["wallet"] and summary["credit_applied_cents"] and not invoice_id:
        card_error = ("the invoice could not be raised, so the gift card was "
                      "not charged; its balance is untouched")
    if card_error and not card_applied:
        # The card did not pay, so the customer owes the whole bill. Say so
        # in the totals rather than only in a warning nobody parses.
        summary = {**summary, "credit_applied_cents": 0,
                   "amount_due_cents": summary["total_cents"]}
    elif card["wallet"] and card_applied != summary["credit_applied_cents"]:
        # The card paid PART: another checkout spent some of it between the
        # gate's read and this debit. What it did pay is tender; the rest
        # is owed, and the totals say so.
        summary = {**summary, "credit_applied_cents": card_applied,
                   "amount_due_cents": summary["total_cents"] - card_applied}

    # total_cents is the GRAND total: what the payer owes, including
    # postage and tax. A response whose "total" was the goods subtotal
    # would be the number a payment gets built from, and the shop would
    # quietly collect the wrong amount.
    result = {"ok": True, "order_id": order_id, "cart_id": cart["id"],
              "subtotal_cents": summary["subtotal_cents"],
              "shipping_cents": summary["shipping_cents"],
              "shipping_free": summary["shipping_free"],
              "discount_cents": summary["discount_cents"],
              "tax_cents": summary["tax_cents"],
              "total_cents": summary["total_cents"],
              "credit_applied_cents": summary["credit_applied_cents"],
              "amount_due_cents": summary["amount_due_cents"],
              "lines": len(summary["lines"]),
              "status_of_order": "draft",
              "note": "order raised; stock moves and the order confirms when "
                      "payment arrives"}
    if promo["code"]:
        result["promo_code"] = promo["code"]
        if redemption_id:
            result["redemption_id"] = redemption_id
        if redemption_error:
            # Reported, never swallowed: the discount was given and the
            # count of it did not land, so a limit is now one use looser
            # than the shop thinks and somebody has to know.
            result["redemption_error"] = redemption_error
    if card["code"]:
        result["gift_card_code"] = card["code"]
        result["gift_card_applied_cents"] = card_applied
        if card_error:
            result["gift_card_error"] = card_error
    if backordered:
        # Named in the response because the shopper has just bought
        # something that is not in the building, and a confirmation that
        # did not say so is how a parcel becomes a complaint.
        result["backordered"] = backordered
        result["note"] = ("order raised; some lines are backordered and ship "
                          "when stock arrives. Stock moves and the order "
                          "confirms when payment arrives")
    if pickup["method"]:
        # Only on an order that actually chose a method. A shipping
        # checkout's response is exactly the dict it was before pickup
        # existed -- no empty "fulfillment_method": "shipping" key, no
        # blank promised_at -- because a caller that has never sent these
        # arguments must not have to learn them.
        result["fulfillment_method"] = pickup["method"]
        if slot is not None:
            result["pickup_slot_id"] = slot["id"]
            result["promised_at"] = _text(slot.get("starts_at"))
            if slot_error:
                result["pickup_slot_error"] = slot_error
        if order_row.get("reserves_stock"):
            held_until = _held_until(base, pickup, slot)
            if held_until:
                # Until when the goods are kept for this shopper if nothing
                # is paid -- what somebody about to drive to the shop needs
                # to know. Absent when the hold does not lapse, and on a
                # shipping order, whose response is exactly what it was.
                result["held_until"] = held_until
    if tracks:
        # The customer's own door, alongside the pay link and for the same
        # reason: this shop sells to guests, so the response and the
        # confirmation email are the only two places the buyer will ever
        # be handed a way back to their own order.
        result["track_path"] = f"/orders/track/{track_token}"
    if carried_on_cart:
        # Reported, not swallowed. Somebody has to know that what the
        # shopper typed did not reach the order the packer will read.
        result["notes_on_cart_only"] = carried_on_cart
    if invoice_error:
        # Say what went wrong rather than returning a cheerful ok: somebody
        # has to raise this bill, and they can only do that if the failure
        # was reported instead of swallowed.
        result["invoice_error"] = invoice_error
        result["note"] = ("order raised, but the invoice could not be: "
                          f"{invoice_error}. The order stands and the invoice "
                          "can be raised again.")
    else:
        result["invoice_id"] = invoice_id
        result["pay_path"] = pay_path
    return result
