"""action_resolve_dispute -- the one door where a dispute and the thing
that compensates it are written together.

POST {dispute_id, resolution_kind, amount_cents?, note?, wallet_id?,
      number?, today?}

This is the same argument action_disposition_return makes about returns
and refunds, and it is the reason this object exists rather than two
screens. Separating "close the dispute" from "issue the compensation" is
how they drift: a shop with a resolved queue and no refunds against it,
or refunds nobody can tie to a claim. Both facts come out of one human
decision -- "she's right, give her the money" -- so both records come out
of one call, and the dispute cannot be closed with one half done.

**The refund goes through the EXISTING gate.** hook_refunds already knows
what a payment can give back (its amount minus prior refunds, never a
bounced payment), and a second opinion about the same ceiling is a second
thing to get wrong -- worse, it would quote a customer a different number
depending on which door their claim came through. So the prospective
refund is handed to that hook in process and its refusal is surfaced
VERBATIM, then the record the hook handed back (stamped invoice_id and
all) is what gets written. A trusted server-side write bypasses hooks by
design, which is exactly why the hook has to be asked explicitly rather
than relied on.

**A credit refuses honestly when there is nowhere to put it.** Store
credit is a wallet entry, wallets are app-billing's, and app-billing is
not a dependency of this package on purpose: a shop that does not sell
credit should not be made to install a billing engine to record a
dispute. When the collection is absent the action says so and names the
app, rather than inventing a credit nobody can spend or -- worse --
closing the dispute as though one had been issued.

**A credit lands in the customer's wallet, and only theirs.** The
customer is the order's customer; a wallet is theirs when its owner is
the order's email or the one active user carrying it. With no order it
is never the dispute's own customer_email, which its opener typed
(0.7.0): it is the account linked to the contact the named payment's
bill is for (contacts.linked_user_id, set by staff), and nobody without one.
It must also be a balance or store_credit wallet
(never a gift card, which belongs to the shop and to whoever holds its
code), and it is active. A body wallet_id only picks among those. It
used to select ANY wallet, so whoever resolved a real complaint could
send the customer's credit to their own wallet, a friend's or a gift
card, and an unknown id answered differently from somebody else's, so
the door also said which wallet ids exist. Every id that is not the
customer's now gets the one answer a customer with no wallet gets, and
writes nothing -- an admin's included (0.6.0): an admin used to be
able to name any wallet, so the decision "the wallet must be the disputed
customer's" (the owner's, 2026-12-06) held for everybody but them.

**A replacement is a real order, confirmed.** Not a draft: the order
schema's own words are that "a draft is not a commitment", and a
resolution that points at a document promising nothing is precisely the
failure hook_disputes exists to prevent. Its lines are copied from the
original at ZERO price, because the customer already paid on the order
being argued about and a replacement priced again would double-count
revenue in every fold that sums order totals. The link back to the
original is provenance in `notes` plus the dispute row itself, and NOT
orders.linked_order_id: that field means one specific thing -- the
drop-ship counterpart -- and action_dropship_order's stock rule reads it.
A field that means two things is a field a gate cannot read.

**Idempotency is the property this object is judged on.** An already
resolved dispute answers ok with a note and does nothing: no second
refund, no second replacement order, no second credit. Belt and braces
behind that, the refund's reason and the replacement order's notes both
carry `disputes/{id}`, and a replay finds its own marker. Two mechanisms
because the failure they guard against is a customer's money going back
twice, which is the one mistake nobody forgives and nobody notices for a
month. Neither of them holds against two requests that overlap: both find
the dispute open and no marker, and both refund. So before composing
anything the action CLAIMS the dispute (disputes.resolution_claim, a
compare-and-set), and a request that finds a live claim is refused with
409 `in_progress`; the claim is released whenever the request ends without
closing the dispute, and one older than ten minutes is taken over.

**A credit has a ceiling.** What the customer paid for the thing argued
about (the dispute's payment, or the received payments on the order's
invoice), less refunds against those payments and credits other disputes
about the same order already issued -- money received, the same unit the
refund ceiling is measured in, and never more than the order's own total.
It used to have none: a 36.00 order could be resolved with 999,999.00 of
spendable credit. An admin may go over it deliberately (`over_ceiling:
true`), nobody by typo.

**The action is the grant for the payout, so it checks its own scope.**
Who: staff by role (object_corrections.staff_refusal); update on the
dispute (its owner, or a manager or owner for any dispute); and for a
refund, replacement or credit a ROLE that may update every dispute
(object_corrections.role_grants), never just owning the row. What from:
_scope reads the order as the caller (staff roles read every order), then
checks under this action's authority that the order's bill and payments
are the order's own account's and that a payment the dispute names is on
that order. It used to ask for update on the order and its payments
instead, which no shipped role holds on orders, so nobody but an admin
could pay out a dispute about a shop order -- and the fix is not to give
managers a general right to edit orders.

The three rules about what a resolution must SAY are hook_disputes', and
this object holds them by ASKING that hook in process -- twice: once
before anything is written, for the endings that need no record, and once
with the finished reference in hand. Trusted server-side writes bypass
hooks by design, so the rule has to travel with the action; asking the
hook rather than restating it is what stops one gate growing two
vocabularies, exactly as the refund ceiling is asked of hook_refunds
rather than recomputed here.
"""

import os
from datetime import date, datetime, timedelta, timezone

import object_access
import object_collections
import object_corrections
import object_execution
import object_identity
import object_ids
import object_money
import object_records
import python_object_runtime

ACTOR = "action_resolve_dispute"

RESOLVED = "resolved"
WITHDRAWN = "withdrawn"

# The schema's own enum, restated only as a list of four values -- the
# RULES about them live in hook_disputes and are asked for, never copied.
RESOLUTION_KINDS = ("refund", "replacement", "credit", "no_action")
NEEDS_A_REASON = "no_action"
# The endings that give something away. Only a role that may update EVERY
# dispute (role:manager, role:owner in this package's rules) or an admin
# may choose one; owning the dispute is not enough.
PAYOUT_KINDS = ("refund", "replacement", "credit")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _cents(value):
    try:
        return int(_text(value) or "0")
    except ValueError:
        return 0


def _call(object_id, payload, *, method="POST"):
    """Run another installed object in process. Returns (result, error); a
    missing object is an error string, never an exception."""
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


def _ask_the_gate(record):
    """Put a prospective dispute row to hook_disputes and hand back its
    refusal, verbatim, or None.

    Fails CLOSED: a gate that cannot be consulted is not a gate that said
    yes, so an unreachable hook refuses the close rather than waving it
    through.
    """
    verdict, error = _call("hook_disputes",
                           {"action": "update", "collection": "disputes",
                            "record": record},
                           method="BEFORE_WRITE")
    if error:
        return {"status": 503,
                "error": (f"The dispute gate could not be consulted ({error}), "
                          f"so this dispute has not been closed. The rule about "
                          f"what a resolution must name lives in hook_disputes "
                          f"and this action refuses to decide without it.")}
    if isinstance(verdict, dict) and verdict.get("error"):
        return {"status": verdict.get("status", 400),
                "error": _text(verdict.get("error"))}
    return None


def _rows(collection, base, relevant, *, access):
    """Every row of ``collection``, or None when it cannot be read. Which
    wallet is the customer's, and whether wallets exist at all, decide
    where the credit goes, so the rows are read whole and the resolution is
    refused when a rule hides any ``relevant`` row from the caller."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except Exception:
        return None
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


def _int_or_none(value):
    try:
        return int(_text(value))
    except ValueError:
        return None


def _mismatch(what):
    return {"status": 409, "code": "order_mismatch",
            "error": (f"{what}, so nothing was issued and the dispute is still "
                      f"open. A dispute pays out only from its own order and "
                      f"that order's own bill and payments.")}


def _no_order():
    return {"status": 409, "code": "order_not_found",
            "error": ("This dispute's order cannot be found, so there is "
                      "nothing to pay out from; nothing was issued and the "
                      "dispute is still open.")}


def _scope(base, access, dispute):
    """What a payout may come out of, read under this action's own checks.

    Returns (order, payments, refusal). ``payments`` are the payments the
    compensation may be measured against or refunded from.

    The action is the grant (docs/package-authoring.md, "An action that is
    the grant"): a manager resolves a dispute about a shop order without any
    right to edit orders or the orders' bills, so this checks for itself
    what that update right used to stand in for:

    - the order is one the caller may READ (staff roles read every order;
      a deny rule the box wrote for them still wins), read as the caller;
    - the order and its bill are one account's: the bill the order names
      belongs to the order's owner and, when it says which order it bills,
      to this order -- orders.invoice_id is not a validated pointer, so an
      order of one account could name another's bill;
    - a payment counts only if it is on that bill and owned like it;
    - a payment the dispute names must be one of those when the dispute
      names an order, and one the caller may read when it names none.

    A refused or missing record gets one answer, without the id.
    """
    payment_id = _text(dispute.get("payment_id"))
    order = {}
    payments = []
    if _text(dispute.get("order_id")):
        order = access.get("orders", _text(dispute.get("order_id")))
        if order is None:
            return {}, [], _no_order()
        account = _text(order.get("owner_id"))
        invoice_id = _text(order.get("invoice_id"))
        if invoice_id:
            try:
                # access: gate evidence (unfenced; refuses if any row is fenced)
                invoice = object_records.get_collection_record(
                    "invoices", invoice_id, base_dir=base)
            except (object_records.RecordNotFoundError,
                    object_records.InvalidRecordIdError,
                    object_collections.CollectionNotFoundError):
                invoice = {}
            except Exception as exc:
                raise Unreadable(f"invoices: {str(exc)[:120]}") from exc
            # The order's own bill decides whose money this is; a bill
            # hidden from the caller refuses the payout.
            access.refuse_if_fenced("invoices", [invoice] if invoice else [])
            if invoice:
                if _text(invoice.get("owner_id")) != account:
                    return {}, [], _mismatch(
                        "This dispute's order and the bill it names belong to "
                        "different accounts")
                source = _text(invoice.get("source_order_id"))
                if source and source != _text(order.get("id")):
                    return {}, [], _mismatch(
                        "The bill this dispute's order names is another "
                        "order's bill")
                def on_the_bill(row):
                    return (_text(row.get("invoice_id")) == invoice_id
                            and _text(row.get("owner_id")) == account)

                payments = [row for row in _history(base, "payments", on_the_bill, access=access)
                            if on_the_bill(row) and access.can("read", "payments", row)]
        if payment_id:
            named = [row for row in payments if _text(row.get("id")) == payment_id]
            if not named:
                return {}, [], _mismatch(
                    "The payment this dispute names is not a payment on its "
                    "order")
            payments = named
    elif payment_id:
        payment = access.get("payments", payment_id)
        payments = [payment] if payment is not None else []
    return order, payments, None


def _payment_for(dispute, payments):
    """The payment this refund compensates.

    A payment dispute names its own payment and that wins outright (_scope
    has already narrowed ``payments`` to it) -- the customer is arguing
    about one charge and refunding a different one would be a new problem.
    Otherwise the earliest non-bounced payment on the order's bill wins,
    deterministically. Splitting one refund across several payments is
    deliberately NOT built here for the same reason app-returns does not
    build it: it needs a rule about which money goes back first, and
    inventing that rule inside a disputes action would be picking an
    accounting policy by accident.
    """
    candidates = [row for row in payments
                  if _text(row.get("status") or "received") != "bounced"]
    candidates.sort(key=lambda row: (_text(row.get("received_on")),
                                     _text(row.get("id"))))
    return candidates[0] if candidates else None


# Kinds a credit may land in as "the customer's wallet". A gift card is
# not: its owner_id is the shop that sold it and it is spent by whoever
# holds the code (wallets.json), so it belongs to no customer.
CUSTOMER_WALLET_KINDS = ("store_credit", "balance")


def _customer_keys(base, dispute, order, payments, access):
    """The owner_ids a wallet of this dispute's customer can carry.

    WHO the customer is: the order's customer when the dispute names an
    order. A dispute that names an order the resolver may not act on
    (`order` came back empty) has a customer nobody here can see, and gets
    no keys at all.

    HOW a wallet is keyed to them, for an order: wallets are owned by a
    user id (the wallets rules filter on $user_id; action_run_template
    opens and spends the caller's own), while app-shop's checkout stamps an
    order with only the email the buyer typed -- no customer_id, and
    orders.customer_id is a contacts row, not a user. So the email is
    resolved to the ONE active user carrying it (signup verifies the
    address before a user is active); none, or more than one, resolves to
    nobody. A wallet keyed by the email itself still matches, compared
    without case. The order's email is written by checkout and afterwards
    only by the order's owner (the shop's account, shop.owner_id) or staff:
    a plain user can write only an order they own, and _scope refuses a
    payout from a bill another account owns, so an order a user made for
    themselves has nothing paid to credit from.

    With NO order (app-disputes 0.7.0, the B3 security review): never the
    dispute's customer_email. The dispute is the opener's own row and its
    email is text they typed: a cashier who opened one with
    action_open_dispute naming a shop payment they may read (or anyone,
    over the record API, naming a payment they may update) and their own
    sign-in's address had a manager's store credit land in their own
    wallet. The customer is instead the account linked to the contact the
    named payment's bill is for (invoices.customer_id -> contacts.linked_user_id,
    a link only staff set, the one app-invoices 0.26.0 uses for a
    time-and-materials invoice's owner),
    read as the resolver; a bill with no such contact, or a dispute that
    names no payment, has no customer to credit (refund the payment, or
    resolve the dispute with an order).
    """
    if _text(dispute.get("order_id")):
        email = _text(order.get("customer_email"))
        if not email:
            return set()
        keys = {email.casefold()}
        try:
            users = object_identity.find_users_by_email(email, base_dir=base)
        except Exception:
            users = []
        active = [user for user in users
                  if _text(user.get("status")) == object_identity.ACTIVE_STATUS
                  and _text(user.get("user_id"))]
        if len(active) == 1:
            keys.add(_text(active[0]["user_id"]).casefold())
        return keys
    linked = _linked_customer(base, payments, access)
    return {linked.casefold()} if linked else set()


def _linked_customer(base, payments, access):
    """The active user the bill of the dispute's ONE named payment is linked
    to through its contact (invoices.customer_id -> contacts.linked_user_id),
    or
    "". Every row is read as the resolver; one hidden from them names
    nobody."""
    if len(payments) != 1:
        return ""
    invoice_id = _text(payments[0].get("invoice_id"))
    try:
        invoice = access.get("invoices", invoice_id) if invoice_id else None
        contact_id = _text((invoice or {}).get("customer_id"))
        contact = access.get("contacts", contact_id) if contact_id else None
    except Exception:
        # Unreadable is not a customer: no credit rather than a guess.
        return ""
    linked = _text((contact or {}).get("linked_user_id"))
    if not linked:
        return ""
    try:
        user = object_identity.get_user(linked, base_dir=base)
    except Exception:
        return ""
    if _text(user.get("status")) != object_identity.ACTIVE_STATUS:
        return ""
    return _text(user.get("user_id"))


def _is_customers_wallet(row, keys):
    return (bool(keys)
            and _text(row.get("owner_id")).casefold() in keys
            and (_text(row.get("kind")) or "balance") in CUSTOMER_WALLET_KINDS
            and _truthy(row.get("is_active") or "true"))


def _wallet_for(base, request, access, dispute, order, payments):
    """Whose credit this is: a wallet of the dispute's customer.

    A body wallet_id only CHOOSES among that customer's wallets. Any other
    id -- somebody else's wallet, a gift card, an inactive wallet, an id
    that does not exist -- gets exactly the answer a customer with no
    wallet gets, so the action cannot be used to send a customer's credit
    elsewhere or to learn which wallet ids exist. An admin is held to the
    same rule (0.6.0); 0.5.x let an admin name any wallet.

    Without a wallet_id: the customer's store_credit wallet first, then
    their balance wallet. Deliberately no invention: a shop that sells to
    guests has no wallet for most of its customers, and issuing credit
    into a wallet nobody owns would be a number the customer can never
    spend.
    """
    keys = _customer_keys(base, dispute, order, payments, access)
    wanted = _text(request.get("wallet_id"))
    # Which of the customer's wallets is first decides where the credit
    # lands: a wallet of theirs hidden from the caller refuses the credit
    # rather than sending it to their other wallet.
    wallets = _rows("wallets", base, lambda row: _is_customers_wallet(row, keys),
                    access=access)
    if wallets is None:
        return None, "wallets"
    theirs = [row for row in wallets if _is_customers_wallet(row, keys)]
    if wanted:
        # The customer's wallets only, for an admin too (app-disputes 0.6.0,
        # the owner's decision B3 of 2026-12-06: "the wallet must be the
        # disputed customer's"). An admin used to name any existing wallet,
        # so one mistyped id credited somebody else with this customer's
        # compensation; an admin who means to move value elsewhere writes
        # that wallet entry as its own act.
        for row in theirs:
            if _text(row.get("id")) == wanted:
                return row, ""
        return None, "no_wallet_for_customer"
    theirs.sort(key=lambda row: CUSTOMER_WALLET_KINDS.index(
        _text(row.get("kind")) or "balance"))
    if theirs:
        return theirs[0], ""
    return None, "no_wallet_for_customer"


def _code(value):
    """A currency or denomination code; blank is the server default, the
    convention the schemas state (a wallet's blank denomination is USD)."""
    return _text(value).upper() or object_money.DEFAULT_CODE


def _dispute_currency(base, dispute, order, *, access):
    """The currency the amount_cents of this dispute is in: the order's,
    or, for a dispute that names only a payment, its invoice's."""
    if order:
        return _code(order.get("currency"))
    invoice_id = ""
    payment_id = _text(dispute.get("payment_id"))
    if payment_id:
        for row in _history(base, "payments", lambda row: _text(row.get("id")) == payment_id,
                            access=access):
            if _text(row.get("id")) == payment_id:
                invoice_id = _text(row.get("invoice_id"))
                break
    currency = ""
    if invoice_id:
        for row in _history(base, "invoices", lambda row: _text(row.get("id")) == invoice_id,
                            access=access):
            if _text(row.get("id")) == invoice_id:
                currency = row.get("currency")
                break
    return _code(currency)


def _currency_mismatch(base, dispute, order, wallet, *, access):
    """A refusal when the wallet holds a different denomination than the
    amount is in, else None. wallet_entries.amount_minor is in the wallet's
    own minor unit, so crediting 500 USD cents into a wallet of another
    denomination would be a different amount of money (the ledger never
    adds across denominations, object_money.same_denomination); there is no
    rate here to convert at, so it fails closed."""
    money = _dispute_currency(base, dispute, order, access=access)
    denomination_id = _text(wallet.get("denomination_id"))
    held = _code("")
    if denomination_id:
        # The field is a pointer at a denominations row; its code is the
        # currency. A pointer that cannot be followed is a wallet whose
        # currency is unknown, which is not a match.
        try:
            # access: gate evidence (unfenced; refuses if any row is fenced)
            denomination = object_records.get_collection_record(
                object_money.DENOMINATIONS_COLLECTION, denomination_id, base_dir=base)
            access.refuse_if_fenced(object_money.DENOMINATIONS_COLLECTION, [denomination])
            held = _code(denomination.get("code"))
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            held = f"an unreadable denomination ({denomination_id})"
    if money == held:
        return None
    return {"status": 409, "code": "currency_mismatch",
            "error": (f"This dispute is in {money} but the wallet holds {held}. "
                      f"A credit is issued in the dispute's own currency, so "
                      f"nothing was issued and the dispute is still open: pick "
                      f"a wallet held in {money}, or refund it instead.")}


def _marker(dispute_id):
    return f"disputes/{dispute_id}"


def _already_refunded(base, dispute_id, *, access):
    """Belt and braces behind the status check: a refund carrying this
    dispute's marker means the money already went back, whatever the
    dispute row says.

    This and its two siblings read strictly (_history): an unreadable
    history used to read as "not yet", so a retry after a crash between
    the compensation and the close sent a second replacement."""
    def marked(row):
        return _marker(dispute_id) in _text(row.get("reason"))

    for row in _history(base, "refunds", marked, access=access):
        if marked(row):
            return row
    return None


def _already_replaced(base, dispute_id, *, access):
    def marked(row):
        return _marker(dispute_id) in _text(row.get("notes"))

    for row in _history(base, "orders", marked, access=access):
        if marked(row):
            return row
    return None


def _already_credited(base, dispute_id, *, access):
    def marked(row):
        return _marker(dispute_id) in _text(row.get("generated_from"))

    for row in _history(base, "wallet_entries", marked, access=access):
        if marked(row):
            return row
    return None


def _copy_lines(base, lines, from_order_id, to_order_id, owner, *, access):
    """The goods, again, at no charge.

    Zero price is the decision worth naming: the customer already paid on
    the order being argued about, so a replacement priced at the catalog
    rate would show up as a second sale in every fold that sums order
    totals, and the shop would appear to have earned money it is in fact
    giving away.
    """
    created = []
    for line in lines:
        if _text(line.get("order_id")) != from_order_id:
            continue
        line_id = object_ids.new_uuid4()
        # access: the dispute's own order, payment, wallet and compensation, after Access.can on the dispute above
        object_records.create_collection_record(
            "order_lines",
            {
                "id": line_id,
                "order_id": to_order_id,
                "product_id": _text(line.get("product_id")),
                "description": _text(line.get("description")),
                "quantity": _text(line.get("quantity")) or "1",
                "unit_price_cents": "0",
                "line_total_cents": "0",
                "tax_rate_bps": "0",
                "line_tax_cents": "0",
                "owner_id": owner,
            },
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "order_lines"))
        created.append(line_id)
    return created


def POST(request):
    base = _base_dir()
    dispute_id = _text(request.get("dispute_id"))
    if not dispute_id:
        return {"status": 400, "error": "dispute_id is required"}

    # The action is the grant: it credits wallets and refunds payments the
    # caller may not touch over the record API, so it asks for itself that
    # the caller is staff (a role the installed execute rules name for this
    # action, or an admin) instead of leaning on a rule that is only asked
    # with enforcement on. Before the lookup, so a customer learns nothing
    # about any dispute, their own included.
    access = object_access.Access(request.get("_identity"), base_dir=base)
    staff = object_corrections.staff_refusal(access, "action_resolve_dispute",
                                             doing="resolve a dispute")
    if staff:
        return staff

    try:
        dispute = object_records.get_collection_record("disputes", dispute_id,
                                                       base_dir=base)
    except Exception:
        return {"status": 404, "error": f"No such dispute: {dispute_id}"}
    # Only someone the disputes API would let UPDATE this dispute may
    # resolve it. Every write below is a trusted server-side write, so this
    # object is the only gate -- it used to let any signed-in user close
    # (and compensate) anyone's dispute (bug-reports/2026-11-28-06-14-26).
    # Asked first, before even the already-resolved answer, which carries
    # the resolution; refused reads exactly like missing. Under the
    # shipped rules that is the dispute's owner, or role:manager or
    # role:owner for any dispute.
    if not access.can("update", "disputes", dispute):
        return {"status": 404, "error": f"No such dispute: {dispute_id}"}

    status = _text(dispute.get("status"))
    if status == RESOLVED:
        # The single most important behaviour in this object. A retried
        # request, a double-clicked button, a replayed queue entry: none of
        # them may send a customer's money back twice or raise a second
        # replacement order. Observable state -- and, for two requests that
        # overlap, the claim below (docs/logic-decisions.md #7).
        return _already_resolved(dispute_id, dispute)

    if status == WITHDRAWN:
        return {"status": 409,
                "error": (f"Dispute {dispute_id} was withdrawn. The customer "
                          f"dropped the claim, and compensating a claim "
                          f"nobody is making would be a payment with no "
                          f"argument behind it -- raise a new dispute if they "
                          f"have come back.")}

    kind = _text(request.get("resolution_kind"))
    note = _text(request.get("note"))
    if kind not in RESOLUTION_KINDS:
        return {"status": 400,
                "error": (f"Unknown resolution_kind {kind or '(blank)'!r}; "
                          f"expected one of {', '.join(RESOLUTION_KINDS)}.")}

    # Who may GIVE something away. Updating the dispute is enough to close
    # it as no_action; a refund, replacement or credit also needs a ROLE
    # that may update every dispute (role:manager and role:owner in this
    # package's rules) or an admin. A cashier holds update only on the
    # disputes they opened, through the registered owner-row grant, which
    # role_grants does not count. This, not a right to edit orders or
    # payments, is the payout authority: what it pays out from is read and
    # checked by _scope under this action's own authority.
    if kind in PAYOUT_KINDS and not object_corrections.role_grants(
            access, "update", collection="disputes", record=dispute):
        return {"status": 403, "code": "payout_needs_manager",
                "error": ("Only a manager or the owner may resolve a dispute "
                          "with a refund, a replacement or store credit. You "
                          "can close it as no_action with a reason, or ask a "
                          "manager to settle it.")}

    # The same three rules the hook enforces, asked of the hook's own
    # checker rather than restated -- trusted server-side writes bypass
    # hooks, so the rule has to travel with the action, and a second
    # wording of it would give one gate two vocabularies. The ref is
    # filled in below once the compensating record exists; only the
    # kind-and-reason half can be checked this early, which is the half
    # that must fail BEFORE anything is written.
    if kind == NEEDS_A_REASON:
        refusal = _ask_the_gate({"id": dispute_id, "status": RESOLVED,
                                 "resolution_kind": kind,
                                 "resolution_note": note})
        if refusal:
            return refusal

    # Every require rule the caller is held to, on the dispute as it is and
    # as it will close, asked before anything is composed: the closing
    # write checks the final row again (row_check), but a refusal there
    # would come after the refund, replacement or credit was written.
    closing = {**dispute, "status": RESOLVED, "resolution_kind": kind, "resolution_note": note}
    if not (access.within_requires("update", "disputes", dispute)
            and access.within_requires("update", "disputes", closing)):
        return {"status": 403, "error": ("A required condition keeps you from resolving this "
                                         "dispute. Nothing was written.")}

    # THE CLAIM, before anything is composed. Without it two overlapping
    # resolutions (a double click) both found no refund marker and both
    # refunded, each inside the payment's ceiling, so the ceiling passed
    # both. Only the request whose compare-and-set lands composes anything;
    # it is released whenever this request ends without closing the
    # dispute, so a refused amount can simply be tried again.
    claim, answer = _claim_the_dispute(base, dispute, access)
    if answer is not None:
        return answer
    try:
        result = _compose_and_close(base, request, access, dispute, kind, note,
                                    claim)
    except Unreadable as exc:
        _release_the_claim(base, dispute_id, claim, access=access)
        return {"status": 503,
                "error": (f"What this dispute has already been given cannot be "
                          f"read right now ({exc}), so nothing was issued and "
                          f"the dispute is still open. Try again in a moment.")}
    except Exception:
        _release_the_claim(base, dispute_id, claim, access=access)
        raise
    if not result.get("ok"):
        _release_the_claim(base, dispute_id, claim, access=access)
    return result


def _already_resolved(dispute_id, dispute):
    return {"ok": True, "dispute_id": dispute_id,
            "resolution_kind": _text(dispute.get("resolution_kind")),
            "resolution_ref": _text(dispute.get("resolution_ref")),
            "refund_id": "", "order_id": "", "wallet_entry_id": "",
            "note": "this dispute was already resolved; no second refund, "
                    "replacement or credit was issued"}


CLAIM_TTL = timedelta(minutes=10)


def _claim_is_live(claim):
    """A claim younger than CLAIM_TTL belongs to a request that may still be
    running. An older one is a request that died; it may be taken over,
    and the compensation markers then find what it had already written."""
    try:
        stamped = datetime.fromisoformat(claim.split(" ", 1)[1])
    except (IndexError, ValueError):
        return True                   # unreadable: assume somebody holds it
    return datetime.now(timezone.utc) - stamped < CLAIM_TTL


def _in_progress(dispute_id):
    return {"status": 409, "code": "in_progress", "dispute_id": dispute_id,
            "error": (f"Dispute {dispute_id} is being resolved by another "
                      f"request right now. Reload it in a moment: nothing was "
                      f"written by this one.")}


def _claim_the_dispute(base, dispute, access):
    """Returns (claim, None) or ("", answer)."""
    dispute_id = _text(dispute.get("id"))
    held = _text(dispute.get("resolution_claim"))
    if held and _claim_is_live(held):
        return "", _in_progress(dispute_id)
    claim = (f"{object_ids.new_uuid4()} "
             f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    try:
        object_records.update_collection_record(
            "disputes", dispute_id, {"resolution_claim": claim},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(dispute),
            row_check=access.row_check("update", "disputes"))
    except object_records.VersionConflictError:
        try:
            fresh = object_records.get_collection_record("disputes", dispute_id,
                                                         base_dir=base)
        except Exception:
            fresh = {}
        if _text(fresh.get("status")) == RESOLVED:
            return "", _already_resolved(dispute_id, fresh)
        return "", _in_progress(dispute_id)
    return claim, None


def _release_the_claim(base, dispute_id, claim, *, access):
    """Clear OUR claim (never somebody else's) when this request ends
    without closing the dispute."""
    try:
        current = object_records.get_collection_record("disputes", dispute_id,
                                                       base_dir=base)
        if _text(current.get("resolution_claim")) != claim:
            return
        # access: claim clear (same row and field this request claimed)
        object_records.update_collection_record(
            "disputes", dispute_id, {"resolution_claim": ""},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(current))
    except Exception:
        pass


def _history(base, collection, relevant, *, access):
    """Rows of `collection`: [] when it is not installed, Unreadable for any
    other failure -- a ceiling computed from an unread history is not a
    ceiling.

    Every row is read, whatever require rule the caller is held to: what
    was paid, refunded, credited and already done for this dispute is the
    evidence its gates sum, and a rule that made it smaller would let money
    or goods out twice. When a rule hides any ``relevant`` row from the
    caller, the resolution is refused (EvidenceFencedError, 403, nothing
    written) rather than decided on part of the evidence."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:
        raise Unreadable(f"{collection}: {str(exc)[:120]}") from exc
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


class Unreadable(Exception):
    pass


def _credit_ceiling(base, dispute, order, payments, *, access):
    """The most store credit this dispute may issue: what the customer
    actually paid for the thing argued about, minus what has already gone
    back for it -- refunds against those payments, and credits issued by
    other disputes about the same order or payment.

    The credit path used to have no ceiling at all (a 36.00 order was
    "resolved" with 999,999.00 of spendable credit). Measured in money
    RECEIVED, on purpose: the money is what a credit compensates, it is
    what the refund path's ceiling is measured in (hook_refunds). An order
    nobody has paid for has a ceiling of zero: it is corrected by amending
    its invoice, not by handing out credit. And never more than the order's
    own total, when it states one: money received over the total (a double
    payment) is the payment's to refund, not the dispute's to credit.

    Only the payments _scope let through count: a ceiling measured in
    somebody else's money let a dispute about their payment credit the
    resolver's own wallet.
    """
    dispute_id = _text(dispute.get("id"))
    payment_id = _text(dispute.get("payment_id"))
    paid_with = [row for row in payments
                 if _text(row.get("status") or "received") == "received"]
    payment_ids = {_text(row.get("id")) for row in paid_with}
    paid = sum(_cents(row.get("amount_cents")) for row in paid_with)
    total = _int_or_none(order.get("total_cents")) if order else None
    if total is not None and total > 0:
        paid = min(paid, total)

    def refunds_these(row):
        return _text(row.get("payment_id")) in payment_ids

    refunded = sum(_cents(row.get("amount_cents"))
                   for row in _history(base, "refunds", refunds_these, access=access)
                   if refunds_these(row))

    order_id = _text(dispute.get("order_id"))

    def sibling(row):
        return (_text(row.get("id")) != dispute_id
                and bool((order_id and _text(row.get("order_id")) == order_id)
                         or (payment_id and _text(row.get("payment_id")) == payment_id)))

    siblings = {_text(row.get("id"))
                for row in _history(base, "disputes", sibling, access=access) if sibling(row)}
    markers = {_marker(other) for other in siblings}

    def credits_these(row):
        return _text(row.get("generated_from")) in markers

    credited = sum(_cents(row.get("amount_minor"))
                   for row in _history(base, "wallet_entries", credits_these, access=access)
                   if credits_these(row) and _cents(row.get("amount_minor")) > 0)
    return max(0, paid - refunded - credited), {
        "paid_cents": paid, "refunded_cents": refunded,
        "credited_by_other_disputes_cents": credited}


def _truthy(value):
    return _text(value).lower() in ("true", "1", "yes", "on")


def _compose_and_close(base, request, access, dispute, kind, note, claim):
    dispute_id = _text(dispute.get("id"))
    order, payments = {}, []
    if kind in PAYOUT_KINDS:
        order, payments, refusal = _scope(base, access, dispute)
        if refusal:
            return refusal
    owner = (_text(order.get("owner_id"))
             or _text(dispute.get("owner_id"))
             or _text(order.get("owner_id"))
             or _text((request.get("_identity") or {}).get("user_id")))
    actor_user = (_text((request.get("_identity") or {}).get("user_id"))
                  or owner)
    when = _text(request.get("today")) or date.today().isoformat()

    resolution_ref = ""
    refund_id = ""
    replacement_id = ""
    entry_id = ""
    amount = _cents(request.get("amount_cents"))

    # --- the compensating record, composed BEFORE the dispute is closed ---
    # Statuses follow facts and never lead them: a dispute marked resolved
    # while its refund is still being argued about by a gate is exactly the
    # lie this package exists to prevent.
    if kind == "refund":
        existing = _already_refunded(base, dispute_id, access=access)
        if existing is not None:
            refund_id = _text(existing.get("id"))
            resolution_ref = f"refunds/{refund_id}"
        else:
            if amount <= 0:
                return {"status": 400,
                        "error": ("A refund of nothing is not a refund: pass "
                                  "amount_cents, or resolve this as no_action "
                                  "with a reason if no money is going back.")}
            payment = _payment_for(dispute, payments)
            if payment is None:
                return {"status": 409,
                        "error": ("No payment to refund against. Money can "
                                  "only go back the way it came, so a refund "
                                  "needs the payment it compensates -- point "
                                  "the dispute at a payment_id, or resolve it "
                                  "as a credit or a replacement.")}
            candidate = {
                "id": object_ids.new_uuid4(),
                "payment_id": _text(payment.get("id")),
                "amount_cents": str(amount),
                "reason": f"{_marker(dispute_id)} {note}".strip()[:300],
                "refunded_on": when,
                # The money's account, not whoever typed the dispute.
                "owner_id": _text(payment.get("owner_id")) or owner,
            }
            # DEFER to the existing ceiling rather than growing a second
            # opinion about it, and surface its words unchanged so the
            # customer is quoted the same number whichever door they came
            # through.
            verdict, error = _call("hook_refunds",
                                   {"action": "create", "collection": "refunds",
                                    "record": candidate},
                                   method="BEFORE_WRITE")
            if error:
                return {"status": 503,
                        "error": (f"The refund gate could not be consulted "
                                  f"({error}), so no money is going anywhere "
                                  f"and the dispute is still open. Refunds are "
                                  f"app-payments' arithmetic and this action "
                                  f"refuses to guess at it.")}
            if isinstance(verdict, dict) and verdict.get("error"):
                return {"status": verdict.get("status", 409),
                        "error": _text(verdict.get("error")),
                        "refund": _text(verdict.get("error"))}
            if isinstance(verdict, dict) and isinstance(verdict.get("record"),
                                                        dict):
                candidate = verdict["record"]
            # access: the dispute's own order, payment, wallet and compensation, after Access.can on the dispute above
            object_records.create_collection_record("refunds", candidate,
                                                    base_dir=base, actor=ACTOR, row_check=access.row_check("create", "refunds"))
            refund_id = _text(candidate.get("id"))
            resolution_ref = f"refunds/{refund_id}"

    elif kind == "replacement":
        existing = _already_replaced(base, dispute_id, access=access)
        if existing is not None:
            replacement_id = _text(existing.get("id"))
            resolution_ref = f"orders/{replacement_id}"
        else:
            if not order:
                return {"status": 409,
                        "error": ("A replacement needs the order it replaces. "
                                  "This dispute names no order_id, so there "
                                  "are no lines to send again and no customer "
                                  "to send them to.")}
            # Read before the replacement order exists: an unreadable
            # order_lines used to make a replacement with no lines at all.
            # The goods sent again: every line of the order, or none. A line
            # hidden from the caller refuses the replacement rather than
            # sending part of the order as though it were all of it.
            lines = _history(base, "order_lines",
                             lambda row: _text(row.get("order_id")) == _text(order.get("id")),
                             access=access)
            replacement_id = object_ids.new_uuid4()
            number = (_text(request.get("number"))
                      or f"{_text(order.get('number'))}-R")
            # access: the dispute's own order, payment, wallet and compensation, after Access.can on the dispute above
            object_records.create_collection_record(
                "orders",
                {
                    "id": replacement_id,
                    "doc_type": "sale",
                    "number": number,
                    "customer_id": _text(order.get("customer_id")),
                    "customer_name": _text(order.get("customer_name")),
                    "customer_email": _text(order.get("customer_email")),
                    "currency": _text(order.get("currency")) or "USD",
                    # Confirmed, not draft. The order schema's own words are
                    # that a draft is not a commitment, and a resolution
                    # pointing at a document that promises nothing is the
                    # failure hook_disputes exists to prevent.
                    "status": "confirmed",
                    "order_date": when,
                    "ship_to_name": _text(order.get("ship_to_name")),
                    "ship_to_address": _text(order.get("ship_to_address")),
                    "customer_note": _text(order.get("customer_note")),
                    "notes": (f"Generated by {ACTOR} [{_marker(dispute_id)} "
                              f"orders/{order['id']}] -- no-charge replacement"),
                    "owner_id": owner,
                },
                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "orders"))
            _copy_lines(base, lines, order["id"], replacement_id, owner, access=access)
            resolution_ref = f"orders/{replacement_id}"

    elif kind == "credit":
        existing = _already_credited(base, dispute_id, access=access)
        if existing is not None:
            entry_id = _text(existing.get("id"))
            resolution_ref = f"wallet_entries/{entry_id}"
        else:
            if amount <= 0:
                return {"status": 400,
                        "error": ("A credit of nothing is not a credit: pass "
                                  "amount_cents, or resolve this as no_action "
                                  "with a reason.")}
            if _rows("wallet_entries", base, lambda row: False, access=access) is None:
                return {"status": 409,
                        "error": ("There is no wallet on this server to credit: "
                                  "store credit is a wallet entry and wallets "
                                  "come from app-billing, which is not "
                                  "installed. Refusing rather than closing this "
                                  "dispute as though credit had been issued -- "
                                  "refund it, replace it, or say no_action and "
                                  "why."),
                        "missing_app": "app-billing"}
            try:
                ceiling, basis = _credit_ceiling(base, dispute, order, payments, access=access)
            except Unreadable as exc:
                return {"status": 503,
                        "error": (f"What was paid and already given back for "
                                  f"this dispute cannot be read right now "
                                  f"({exc}), so no credit was issued and the "
                                  f"dispute is still open.")}
            if amount > ceiling and not (access.is_admin
                                         and _truthy(request.get("over_ceiling"))):
                # An admin may knowingly give more than was paid (goodwill),
                # but has to say so; nobody does it by typo.
                return {"status": 409, "code": "credit_over_ceiling",
                        "ceiling_cents": str(ceiling), **{
                            key: str(value) for key, value in basis.items()},
                        "error": (f"A credit of {amount} is more than this "
                                  f"dispute can give back: {ceiling} (paid "
                                  f"{basis['paid_cents']}, less refunds and "
                                  f"other disputes' credits). Nothing was "
                                  f"issued; the dispute is still open.")}
            wallet, problem = _wallet_for(base, request, access, dispute, order, payments)
            if wallet is None:
                return {"status": 409,
                        "error": (f"No wallet to credit ({problem}). A credit "
                                  f"has to land somewhere the customer can "
                                  f"spend it: pass the id of one of the "
                                  f"customer's own wallets, or open a wallet "
                                  f"for this customer first. A credit issued "
                                  f"into a wallet nobody owns is a number that "
                                  f"never becomes money."),
                        "missing_wallet": problem}
            mismatch = _currency_mismatch(base, dispute, order, wallet, access=access)
            if mismatch:
                return mismatch
            entry_id = object_ids.new_uuid4()
            # access: the dispute's own order, payment, wallet and compensation, after Access.can on the dispute above
            object_records.create_collection_record(
                "wallet_entries",
                {
                    "id": entry_id,
                    "wallet_id": _text(wallet.get("id")),
                    # Positive: credit is money going TO the customer, and
                    # the sign convention is the ledger's, not ours.
                    "amount_minor": str(amount),
                    "kind": "adjustment",
                    "description": note or f"Dispute {dispute_id} resolved as "
                                           f"store credit",
                    "reference": _marker(dispute_id),
                    "generated_from": _marker(dispute_id),
                    "owner_id": _text(wallet.get("owner_id")) or owner,
                },
                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "wallet_entries"))
            resolution_ref = f"wallet_entries/{entry_id}"

    # --- the paperwork, last ------------------------------------------------
    patch = {
        "status": RESOLVED,
        "resolution_kind": kind,
        "resolution_ref": resolution_ref,
        "resolved_by": actor_user,
        "resolved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if note:
        patch["resolution_note"] = note
    # Asked of the gate without the claim, which is this action's
    # bookkeeping and not part of the resolution.
    gate_patch = dict(patch)

    # The gate, asked one final time with the ref now filled in. It cannot
    # refuse a resolution this action just composed, and that is exactly
    # the point: if it ever does, the two have drifted and the dispute
    # stays open rather than closing over a record nobody can find.
    refusal = _ask_the_gate({**dispute, **gate_patch})
    if refusal:
        return {**refusal,
                "resolution_ref": resolution_ref,
                "note": "the compensating record was written but the dispute "
                        "was NOT closed; it is still open for somebody to "
                        "finish"}

    # Closed and unclaimed in one write: `resolved` is now the guard.
    patch["resolution_claim"] = ""
    object_records.update_collection_record("disputes", dispute_id, patch,
                                            base_dir=base, actor=ACTOR,
                                            preserve_read_only=True,
                                            row_check=access.row_check("update", "disputes"))

    return {"ok": True, "dispute_id": dispute_id, "resolution_kind": kind,
            "resolution_ref": resolution_ref, "refund_id": refund_id,
            "order_id": replacement_id, "wallet_entry_id": entry_id,
            "amount_cents": str(amount) if amount > 0 else "0",
            "status_of_dispute": RESOLVED, "date": when}
