"""Pre-write hook for usage_events: usage is positive.

Negative usage is not a correction, it is a mistake or an attack: usage is
measured, and a correction to a bill is a credit on the invoice or a wallet
entry, never a negative measurement retroactively unmeasuring something
that happened (docs/logic-decisions.md #3).

This stays code because the rule is "greater than zero" on a decimal, and a
schema `validation.min` is inclusive: `min: 0` would admit a zero.

"One call, one charge" -- the retried event_id that must not be billed
twice -- is no longer here. The schema declares `event_id` unique per
owner, which object_records checks inside the write lock for every writer;
the hook's own look-before-write read ran before the lock, so two
overlapping retries each found nothing and both landed.
"""

from decimal import Decimal, InvalidOperation


def BEFORE_WRITE(request):
    if request.get("action") != "create":
        return None
    record = request.get("record") or {}

    try:
        quantity = Decimal(str(record.get("quantity") or "0"))
    except InvalidOperation:
        return None  # schema validation reports the type error properly
    if quantity <= 0:
        return {"error": ("Usage quantity must be positive. A correction is a credit "
                          "on the bill, never a negative measurement that unmeasures "
                          "something that already happened."),
                "status": 400}
    return None
