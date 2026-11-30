"""Pre-write hook for pickup_slots: a window cannot already hold more than
it can.

One gate, the one the schema has no way to say: a comparison between two
fields. `capacity` and `orders_taken` are integers, and the schema declares
each `validation.min` 0 -- so neither can be negative, for every writer,
which is what this hook used to check by hand. (Zero capacity is legal and
means something useful -- "this window exists and is full", a different
sentence from is_open=false's "we are not open then".)

**orders_taken may not exceed capacity, and the refusal carries both
numbers.** A gate that only says "no" leaves whoever is fixing the slot
guessing which of the two figures is wrong -- exactly the objection
hook_shipment_lines' three-number refusal answers on the shipping side.

**The race this does NOT stop, and must not be read as stopping.** Two
shoppers can pass action_checkout's capacity gate for the last place in
one window; the second increment then pushes orders_taken past capacity
for real. Checkout writes through object_records directly, which is a
trusted server-side path and bypasses hooks by design
(docs/validation-and-logic.md), so that write lands. THAT IS DELIBERATE
AND IT IS THE POINT: the oversell is a fact about what happened, and the
shop needs to see it on the row it happened to so somebody can ring the
customer. What this hook refuses is a NUMBER SOMEBODY TYPED -- an
operator editing a slot in a form, or an API client posting one -- and a
typo is not a fact. The same split hook_shipment_lines and
action_create_shipment already carry, named in both files so neither is
removed on the assumption the other covers it.
"""


def _text(value):
    return str(value if value is not None else "").strip()


def _int(value, default=None):
    """The integer a field holds, or `default` when it holds nothing and
    None when it holds something that is not one.

    None means "schema validation owns this error": a hook that invented
    its own message for a non-integer would produce two different
    refusals for one mistake depending on which gate saw it first.
    """
    text = _text(value)
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        return None


def BEFORE_WRITE(request):
    action = _text(request.get("action"))
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}

    capacity = _int(record.get("capacity"), 0)
    taken = _int(record.get("orders_taken"), 0)
    if capacity is None or taken is None:
        return None  # schema validation owns the type error

    if taken > capacity:
        starts_at = _text(record.get("starts_at"))
        when = f" starting {starts_at}" if starts_at else ""
        return {"error": (f"That slot{when} would hold more orders than it "
                          f"can: capacity {capacity}, orders taken {taken}. "
                          f"Raise the capacity if the shop really can serve "
                          f"{taken} in that window -- do not raise the count, "
                          f"which is a record of orders that exist."),
                "status": 409}

    return None
