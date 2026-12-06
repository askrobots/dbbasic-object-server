"""action_cart -- the basket verbs: get, add, set, remove, clear.

POST {session_token?, action, product_id?, quantity?, line_note?,
      modifiers?, modifier_cents?, cart_item_id?}

**The server mints the session token.** A basket is found by its token
and by nothing else, so the token is a bearer capability: whoever holds it
reads the basket, edits it and checks it out, and a basket that has been
checked out answers with its order's pay and tracking links. It used to be
whatever the client sent -- "a" opened a basket on "a", and a second caller
sending "a" read it. Now an `add` with no session_token opens a basket on
`secrets.token_urlsafe(24)` and the response carries it (`session_token`)
for the client to keep and send back. A request over HTTP (it carries
`_identity`, which the server sets and a client cannot remove) is refused
a token shorter than object_cart.MIN_SESSION_TOKEN_LENGTH or outside the
URL-safe alphabet, and an `add` on a token no basket has ever carried, so
a client cannot choose one; `get`, `remove` and `clear` on an unknown
token answer with an empty basket, which reveals nothing. An in-process
caller -- a test, another object -- is server code and may still name its
own token. site_shop forwards its request's `_identity`, so the public
page is held to the HTTP rule and takes the token this object mints.

One object rather than five, because these are the same operation with a
different argument and splitting them would mean five copies of "find or
make this session's basket". The verb is data, which is the same reason
the scheduler's tasks are data.

No stock is touched here and no price is refreshed here. Adding to a
basket is not a commitment: reserving stock on add is how a shop shows
"sold out" for goods nobody bought, and quietly repricing a basket is how
a shopper is charged something they never agreed to. Both are decided at
checkout, where a person is looking.

One thing IS refused here, and it is a merchandising rule rather than a
stock one: a product that has variants and no price of its own is a
display heading, not a thing. "Tote bag" is what somebody is looking for;
"Tote bag, medium, navy" is what they can actually be sent, and it is a
products row of its own with its own SKU, price and stock level (see
products.json's own description on why a variant IS a product). Adding
the heading would put a line with no price on an order nobody can pick,
so it is refused HERE, in the object that owns the rule, and the refusal
names the options -- a "no" that does not say what to do instead is a
lost sale. site_shop mirrors the same rule when it decides whether to
draw an Add button, so the page never offers what this would refuse.

**In store only is refused here too** (products.in_store_only): the owner
wanted a flag "to not allow pick reservations, because sometimes you'd
have a special only upon entry", where the people queueing in the shop --
or holding a numbered ticket -- must not be overtaken by somebody's phone.
Such a product never enters an online basket; the counter sells it from
the back office, which this object never sees. So does the optional
products.online_max_per_order, counted across the basket's lines of that
product. The sentence is object_reservations.online_refusal, the same one
checkout and the locked check give.

**An instruction is not a product, and it makes its own line.** A large
latte is genuinely its own product with its own SKU, price and stock, and
variants-as-products above already handles that correctly. "No onions" is
not a product: it has no SKU, it is true of one line of one order, and a
catalogue row per instruction would be thousands of dead products. So a
line carries `line_note` and `modifier_cents` ("oat milk +60c" is the
same instruction with a price delta, which is why the delta lives on the
line rather than in the price book), and two adds of the same product
with DIFFERENT instructions are two lines rather than a quantity of two.
That is not a nicety: one burger with no onions and one with is two
things to make, and merging them on product_id alone would send the cook
a line they cannot follow. Same product, same instruction, same delta
still merges, so a shop that never types a note sees exactly the basket
it saw before.

`set` and `remove` take an optional `cart_item_id` to say WHICH line,
because product_id stopped being unique the moment two lines could share
one. Without it they fall back to the first line for that product --
today's behaviour, kept so every existing caller still works -- and
site_shop always sends the id, so the page is never the caller guessing.

**A negative modifier is refused.** action_cart is a PUBLIC object (a
basket must not require an account), so anything the request can put into
money is something a stranger can put into money, and "-500" would be a
shopper pricing their own lunch. A genuine discount is a pricing decision
that belongs in the price book or in a variant with its own price, never
in a field the buyer fills in.

**The request says which extra, never what it costs.** The paragraph above
used to end "when a modifier picker eventually exists, its prices must be
looked up server-side", and until then the request's own `modifier_cents`
was trusted as long as it was not negative -- so a latte with
`line_note: "oat milk", modifier_cents: 0` went through checkout at the
plain price, and the cook, who reads the note, made the oat latte. A café
run found it. Now the product declares its extras and their prices
(products.modifiers, {"Oat milk": 60}), the request names them
(`modifiers: ["Oat milk"]`, or "Oat milk, Extra shot" from a form), and the
line's modifier_cents is the sum this object looks up. A request that
still sends modifier_cents is refused unless it is exactly that sum, so an
older client that sent the right number keeps working and one that sent
its own number is told the shop's. An unknown extra is refused with the
list of real ones. A note that simply IS a priced extra's label ("oat
milk", "+ extra shot") is refused too, because the note reaches the cook
and is never money; it is a guard against the obvious case, not a parser.

**A quantity is money as well.** 0.001 of a 400c latte rounded to a 0c
line and checked out as a free order, with a whole latte on the ticket.
A quantity must be finite and above zero, whole unless the product is
sold by measure (a unit such as kg or hour, object_cart.sold_by_measure),
and never so small that a priced line rounds to nothing.
"""

import json
import os
import secrets

import object_cart
import object_ids
import object_access
import object_records
import object_reservations

ACTOR = "action_cart"

ACTIONS = ("get", "add", "set", "remove", "clear")

INACTIVE = ("false", "0", "no", "off")

# order_lines.line_note's max_length, which the extras and the note share.
NOTE_LIMIT = 300


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _shop_owner(base):
    """Whose shop this is -- the owner stamped on anonymous baskets.

    A cart always belongs to somebody so that permissions have something
    to filter on; before anyone signs in, that somebody is the shop.
    """
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == "shop.owner_id" and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return "shop"


def _price_cents(product):
    try:
        return int(_text(product.get("price_cents")) or 0)
    except (TypeError, ValueError):
        return 0


def _options(product):
    """The option map a variant declares, or {} for anything that is not
    one.

    Parsed here as well as in site_shop rather than shared through a
    module: it is six lines, and a page and an action reaching for the
    same import across an object boundary is a coupling neither of them
    needs. Bad JSON is {} -- a mistyped brace must not decide whether a
    product can be sold.
    """
    raw = _text(product.get("options"))
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return ({str(key): str(value) for key, value in parsed.items()}
            if isinstance(parsed, dict) else {})


def _variants_of(base, product_id, *, access):
    """The variants that display under this product and are still on sale.

    Read fresh every time. This is the gate that decides whether a row is
    a thing or a heading, and a stale answer either sells a heading or
    refuses a real product.
    """
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records("products", base_dir=base)
    except Exception:
        return []
    variants = [row for row in rows
                if _text(row.get("parent_product_id")) == product_id
                and _text(row.get("id")) != product_id
                and _text(row.get("is_active")).lower() not in INACTIVE]
    # A variant hidden from the caller would make its heading read as a
    # thing for sale: it refuses instead.
    access.refuse_if_fenced("products", variants)
    return variants


def _modifier_cents(value):
    """The line's price delta, or None when it is not a whole number of
    minor units. None is a REFUSAL upstream, not a zero: silently reading
    "sixty pence" as no charge is the shop giving the oat milk away."""
    raw = _text(value)
    if not raw:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _extras_key(labels):
    return sorted(label.casefold() for label in labels)


def _same_line(item, product_id, note, labels):
    """Is this basket line the same THING as what is being added?

    Product, instruction and extras all three. Two burgers where one has no
    onions are two lines, because they are two things to make.
    """
    return (_text(item.get("product_id")) == product_id
            and _text(item.get("line_note")) == note
            and _extras_key(object_cart.chosen_modifiers(item.get("modifiers")))
            == _extras_key(labels))


def _offered(product):
    """The extras a refusal names, so a "no" says what to send instead."""
    declared = object_cart.declared_modifiers(product)
    if not declared:
        return "this product takes no priced extras"
    return "this product offers " + ", ".join(
        f"{label} ({cents / 100:.2f})" for label, cents in declared.items())


def _find_cart(base, token, *, access):
    try:
        # access: guest basket: found by its unguessable session_token; its items are the basket's own
        rows = access.fenced("carts", object_records.read_collection_records("carts", base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return None, "shop not installed (carts absent)"
    for row in rows:
        if _text(row.get("session_token")) == token and _text(row.get("status")) == "open":
            return row, ""
    return None, ""


def _token_known(base, token, *, access):
    """Has any basket, open or long since checked out, carried this token?

    The proof a token was minted here: this object is the only thing that
    writes carts, and it opens one only on a token it minted (or that an
    in-process caller named)."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records("carts", base_dir=base)
    except Exception:
        return False
    matches = [row for row in rows if _text(row.get("session_token")) == token]
    access.refuse_if_fenced("carts", matches)
    return bool(matches)


def _items_of(base, cart_id, *, access):
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records("cart_items", base_dir=base)
    except Exception:
        return []
    # The basket's lines are shown, and they are also what the per-order
    # online limit counts: a line hidden from the caller refuses rather
    # than letting the limit be passed.
    items = [row for row in rows if _text(row.get("cart_id")) == cart_id]
    access.refuse_if_fenced("cart_items", items)
    return items


def _promised(base, product_ids, *, access):
    """{product_id: object_reservations.promise(...)} for the tracked
    products among these -- AVAILABLE (on hand less what live online orders
    hold), never on hand, and never anything about whose orders those are.
    A product or a shelf that cannot be read is simply left out: the basket
    is a view, and checkout is where the answer is enforced."""
    import object_stock
    out = {}
    if not product_ids:
        return out
    try:
        held = object_reservations.read_holds(base)
        low = object_reservations.low_stock_threshold(base)
    except Exception:
        return out
    for product_id in product_ids:
        try:
            # access: storefront catalog: the shop page shows live products to anyone, by design
            product = access.fenced_row("products", object_records.get_collection_record("products", product_id,
                                                           base_dir=base))
            if not object_reservations.tracked(product):
                continue
            on_hand = object_stock.total_quantity(product_id, base_dir=base)
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            continue
        out[product_id] = object_reservations.promise(
            on_hand - held.get(product_id, 0), low=low)
    return out


def _state(base, cart, items, *, access):
    summary = object_cart.totals(items)
    # The extras each line carries, by name, beside the money they cost --
    # only on lines that have any, so a basket without extras reads exactly
    # as it always has.
    extras = {_text(item.get("id")): object_cart.chosen_modifiers(item.get("modifiers"))
              for item in items}
    for line in summary["lines"]:
        if extras.get(line["cart_item_id"]):
            line["modifiers"] = extras[line["cart_item_id"]]
    # What the shelf can still promise for each line's product, so a basket
    # says "only 2 left" or "sold out" before checkout has to refuse it.
    promised = _promised(base, {_text(item.get("product_id")) for item in items}, access=access)
    for line in summary["lines"]:
        if line.get("product_id") in promised:
            line["stock"] = promised[line["product_id"]]
    return {"ok": True, "cart_id": cart["id"],
            "session_token": _text(cart.get("session_token")),
            "status": _text(cart.get("status")), **summary}


def POST(request):
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    base = _base_dir()
    token = _text(request.get("session_token"))
    action = _text(request.get("action")) or "get"
    if action not in ACTIONS:
        return {"status": 400,
                "error": f"action must be one of {', '.join(ACTIONS)}"}
    over_http = "_identity" in request
    minted = False
    if not token:
        if action != "add":
            # No basket yet, and nothing to look at: an empty basket, with
            # no token, because none is minted until something goes in.
            return {"ok": True, "cart_id": "", "session_token": "",
                    "status": "open", "lines": [], "subtotal_cents": 0,
                    "count": "0"}
        token, minted = secrets.token_urlsafe(object_cart.SESSION_TOKEN_BYTES), True
    elif over_http:
        refused = object_cart.session_token_problem(token)
        if refused:
            return {"status": 400, "error": refused,
                    "code": "unknown_session_token"}

    cart, problem = _find_cart(base, token, access=access)
    if problem:
        return {"ok": True, "skipped": problem}

    if cart is None:
        if action in ("get", "remove", "clear"):
            # Nothing to look at and nothing to remove: an empty basket is
            # a perfectly good answer, not a 404.
            return {"ok": True, "cart_id": "", "session_token": token,
                    "status": "open", "lines": [], "subtotal_cents": 0, "count": "0"}
        if over_http and not minted and not _token_known(base, token, access=access):
            # A token no basket has carried was chosen by the client, not
            # minted here -- see the module docstring.
            return {"status": 404,
                    "error": object_cart.session_token_problem(""),
                    "code": "unknown_session_token"}
        # access: guest basket: found by its unguessable session_token; its items are the basket's own
        cart = object_records.create_collection_record(
            "carts",
            {"id": object_ids.new_uuid4(), "session_token": token, "status": "open",
             "currency": "USD", "owner_id": _shop_owner(base)},
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "carts"))

    items = _items_of(base, cart["id"], access=access)

    if action == "get":
        return _state(base, cart, items, access=access)

    if action == "clear":
        # Every line is asked of the caller's require rules for delete
        # before the first goes, so a refusal never half-empties a basket.
        access.refuse_if_fenced("cart_items", items, "delete")
        for item in items:
            # access: guest basket: found by its unguessable session_token; its items are the basket's own
            object_records.delete_collection_record(
                "cart_items", item["id"], base_dir=base, actor=ACTOR)
        return _state(base, cart, [], access=access)

    product_id = _text(request.get("product_id"))
    cart_item_id = _text(request.get("cart_item_id"))
    if not product_id and not cart_item_id:
        return {"status": 400,
                "error": "product_id (or cart_item_id) is required for this action"}

    note = _text(request.get("line_note"))
    modifier = _modifier_cents(request.get("modifier_cents"))
    if modifier is None:
        return {"status": 400,
                "error": "modifier_cents must be a whole number of minor "
                         "units -- 60 for sixty cents, not \"0.60\"."}
    if modifier < 0:
        # See the module docstring: this object is public, so a negative
        # delta is a stranger pricing their own lunch. A real discount is a
        # price-book decision, not something the buyer types.
        return {"status": 400,
                "error": "A modifier can add to a line's price, never take "
                         "money off it. A discount is a price the shop sets, "
                         "not one the basket asks for."}

    if action == "add":
        existing = None          # found below, once the extras are priced
    elif cart_item_id:
        existing = next((i for i in items
                         if _text(i.get("id")) == cart_item_id), None)
    else:
        existing = next((i for i in items
                         if _text(i.get("product_id")) == product_id), None)
    if not product_id and existing is not None:
        # Addressed purely by line id: the line already knows what it is.
        product_id = _text(existing.get("product_id"))
    if not product_id:
        return {"status": 400,
                "error": "No line with that cart_item_id is in this basket."}

    if action == "remove":
        if existing:
            access.refuse_if_fenced("cart_items", [existing], "delete")
            # access: guest basket: found by its unguessable session_token; its items are the basket's own
            object_records.delete_collection_record(
                "cart_items", existing["id"], base_dir=base, actor=ACTOR)
            items = [i for i in items if i["id"] != existing["id"]]
        return _state(base, cart, items, access=access)

    try:
        # access: storefront catalog: the shop page shows live products to anyone, by design
        product = access.fenced_row("products", object_records.get_collection_record(
            "products", product_id, base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        product = None
    if not product:
        return {"status": 404, "error": f"No such product: {product_id}"}
    if _text(product.get("is_active")).lower() in INACTIVE:
        return {"status": 409,
                "error": f"{_text(product.get('name')) or product_id} is not for sale."}
    if object_reservations.in_store_only(product):
        # Sold to the people in the shop, never put in an online basket --
        # the special that exists only upon entry (products.in_store_only).
        # Refused HERE, where the shopper is looking, and again at checkout
        # and by the locked check, for a basket filled before the flag was
        # set and for any other writer.
        return {"status": 409, "code": "in_store_only",
                "error": object_reservations.online_refusal(product, 1)}

    variants = _variants_of(base, product_id, access=access)
    if variants and _price_cents(product) <= 0:
        name = _text(product.get("name")) or product_id
        # Name the options in the sentence AND hand back the ids: the
        # sentence is for the shopper reading a page, the list is for an
        # API client or an agent that has to pick one without scraping
        # prose. Both, because this refusal is the whole of the guidance
        # either of them gets.
        choices = [{"product_id": _text(variant.get("id")),
                    "label": " / ".join(
                        value for value in _options(variant).values() if value)
                             or _text(variant.get("name")),
                    "price_cents": str(_price_cents(variant))}
                   for variant in variants]
        # "Choose a size" beats "choose an option" when the seller has said
        # what the axis is called -- it is their word for it, and reading
        # it back is the difference between a form and a conversation.
        axes = []
        for variant in variants:
            for key in _options(variant):
                if key not in axes:
                    axes.append(key)
        what = " and ".join(axes) if axes else "option"
        listed = ", ".join(choice["label"] for choice in choices)
        return {"status": 409,
                "error": f"{name} comes in more than one {what}. "
                         f"Choose one: {listed}.",
                "product_id": product_id,
                "options": choices}

    asked_quantity = object_cart._num(request.get("quantity"), 1)
    if not asked_quantity.is_finite():
        return {"status": 400, "error": "The quantity must be a number."}
    if action == "set" and asked_quantity <= 0:
        # Setting a line to nothing removes it: nothing about its extras or
        # its note can stop a shopper taking a thing OUT of a basket.
        if existing:
            access.refuse_if_fenced("cart_items", [existing], "delete")
            # access: guest basket: found by its unguessable session_token; its items are the basket's own
            object_records.delete_collection_record(
                "cart_items", existing["id"], base_dir=base, actor=ACTOR)
            items = [i for i in items if i["id"] != existing["id"]]
        return _state(base, cart, items, access=access)

    # THE EXTRAS, PRICED HERE. The request names them; what they cost is
    # what the product declares (see the module docstring). On `set` an
    # unstated list keeps the line's own.
    if action == "add" or "modifiers" in request or existing is None:
        names = object_cart.chosen_modifiers(request.get("modifiers"))
    else:
        names = object_cart.chosen_modifiers(existing.get("modifiers"))
    labels, modifier_price, unknown = object_cart.price_modifiers(product, names)
    if unknown:
        return {"status": 400,
                "error": f"{_text(product.get('name')) or product_id} has no extra "
                         f"called {', '.join(unknown)}; {_offered(product)}.",
                "modifiers": object_cart.declared_modifiers(product)}
    if (_text(request.get("modifier_cents"))
            and modifier != modifier_price):
        return {"status": 400,
                "error": f"An extra's price is the shop's, not the basket's: "
                         f"name the extra in `modifiers` and it is priced for "
                         f"you ({modifier_price} for what this line names; "
                         f"{_offered(product)}).",
                "modifier_cents": modifier_price,
                "modifiers": object_cart.declared_modifiers(product)}
    modifier = modifier_price
    stated_note = (note if (action == "add" or "line_note" in request)
                   else _text((existing or {}).get("line_note")))
    asked = object_cart.note_names_a_priced_extra(stated_note, product, labels)
    if asked:
        cents = object_cart.declared_modifiers(product)[asked]
        return {"status": 400,
                "error": f"{asked} is an extra this shop charges "
                         f"{cents / 100:.2f} for: choose it in `modifiers` "
                         f"rather than writing it in the note.",
                "modifiers": object_cart.declared_modifiers(product)}

    if len("; ".join([*labels, stated_note] if stated_note else labels)) > NOTE_LIMIT:
        # The extras and the note travel to the order line together
        # (action_checkout's _kitchen_note), and order_lines.line_note holds
        # 300 characters: refused here, where the shopper can shorten it,
        # rather than at checkout with the order half written.
        return {"status": 400,
                "error": f"The extras and the note on this line come to more "
                         f"than {NOTE_LIMIT} characters; shorten the note."}

    if action == "add":
        # Product, instruction and extras: same three, same line.
        existing = next((i for i in items
                         if _same_line(i, product_id, note, labels)), None)

    wanted = asked_quantity
    if action == "add" and existing:
        wanted = object_cart._num(existing.get("quantity")) + wanted
    if wanted > 0:
        problem = object_cart.quantity_problem(wanted, product)
        if problem:
            return {"status": 400, "error": problem}
        # The per-order online limit counts every line of this product in
        # the basket, not just this one (products.online_max_per_order).
        others = sum((object_cart._num(i.get("quantity")) for i in items
                      if _text(i.get("product_id")) == product_id
                      and (existing is None or i.get("id") != existing.get("id"))),
                     object_cart._num(0))
        limit = object_reservations.online_refusal(product, wanted + others)
        if limit:
            return {"status": 409, "code": "online_limit", "error": limit}
    if wanted <= 0:
        if existing:
            access.refuse_if_fenced("cart_items", [existing], "delete")
            # access: guest basket: found by its unguessable session_token; its items are the basket's own
            object_records.delete_collection_record(
                "cart_items", existing["id"], base_dir=base, actor=ACTOR)
            items = [i for i in items if i["id"] != existing["id"]]
        return _state(base, cart, items, access=access)

    if existing:
        changes = {"quantity": str(wanted)}
        # On `set`, a stated instruction or delta EDITS the line -- somebody
        # correcting "no onions" to "extra onions" is changing this line,
        # not buying a different thing. Only what was actually stated: an
        # ordinary quantity update must not silently wipe a note the
        # shopper typed a minute ago.
        if "line_note" in request:
            changes["line_note"] = note
        if "modifier_cents" in request or "modifiers" in request:
            changes["modifier_cents"] = str(modifier)
            changes["modifiers"] = json.dumps(labels) if labels else ""
        # access: guest basket: found by its unguessable session_token; its items are the basket's own
        object_records.update_collection_record(
            "cart_items", existing["id"], changes,
            base_dir=base, actor=ACTOR, row_check=access.row_check("update", "cart_items"))
        for item in items:
            if item["id"] == existing["id"]:
                item.update(changes)
    else:
        # access: guest basket: found by its unguessable session_token; its items are the basket's own
        item = object_records.create_collection_record(
            "cart_items",
            {"id": object_ids.new_uuid4(), "cart_id": cart["id"],
             "product_id": product_id,
             "description": _text(product.get("name")) or product_id,
             "quantity": str(wanted),
             # Stamped now; compared, never silently replaced, at checkout.
             "unit_price_cents": str(product.get("price_cents") or 0),
             # What was asked for on this line, and what asking cost.
             "line_note": note,
             "modifier_cents": str(modifier),
             # Which extras, so checkout can re-price them and the cook is
             # told what was paid for.
             "modifiers": json.dumps(labels) if labels else "",
             "owner_id": _text(cart.get("owner_id"))},
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "cart_items"))
        items.append(item)

    return _state(base, cart, items, access=access)
