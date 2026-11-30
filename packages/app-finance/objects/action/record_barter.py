"""action_record_barter -- book a barter as what it is: a sale and a purchase,
each at fair value, through a clearing account.

POST {"reference": "BARTER-7", "date": "2026-11-30", "counterparty": "Joe's Print",
      "given": "Catering for 20", "given_value_cents": 40000, "tax_rate_bps": 825,
      "received": "500 menus printed", "received_value_cents": 40000,
      "received_account": "<fin_accounts id: an expense or an asset>"}

**Decision 6 (owner, 2026-11-30).** A barter is a sale and a purchase at fair
value, taxable, via a clearing account. Swapping catering for printing with
no money changing hands is still revenue the shop earned and a cost it
incurred; booking nothing (or netting the two) hides both, and hides the
sales tax owed on the sale.

Two journals, each idempotent by the reference (barter/<reference>:sale and
:purchase), both posted:

    sale      DR Barter Clearing   given + tax
              CR Revenue           given
              CR Sales Tax Payable tax          (half-up, at tax_rate_bps)
    purchase  DR received_account  received
              CR Barter Clearing   received

What is left in Barter Clearing is the difference the two sides still owe
each other (boot, or the tax the counterparty pays in cash); it is settled
by an ordinary payment, and the clearing account showing it is the point.

Accounts: barter.journal.clearing_account, payments.journal.revenue_account
and, where there is tax, payments.journal.tax_account (app_settings; account
setup maps them for a double-entry chart). An unmapped account refuses with
the setting to set; nothing is booked half.

Only the books' keepers run this (role:finance, role:owner; admins). What is
NOT decided, and so not done: input tax on what was received (whether the
shop may reclaim tax on the printing) -- the purchase is booked at fair
value with no input tax (docs/logic-decisions.md, open questions).
"""

import os
import re
from decimal import ROUND_HALF_UP, Decimal

import object_finance
import object_records

ACTOR = "action_record_barter"
_KEEPERS = {"admin", "finance", "owner"}


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _setting(base, key):
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row.get("value"))
    except Exception:
        pass
    return ""


def _cents(value):
    text = _text(value)
    if not re.fullmatch(r"\d+", text):
        return None
    return int(text)


def barter_journals(*, given_value, received_value, tax_rate_bps, clearing, revenue,
                    tax_account, received_account):
    """The two journals' lines, or raise ValueError. Pure: the decision's
    arithmetic in one place."""
    tax = int((Decimal(given_value) * Decimal(tax_rate_bps) / Decimal(10000)).to_integral_value(
        rounding=ROUND_HALF_UP)) if tax_rate_bps else 0
    sale = [{"account_id": clearing, "debit_cents": given_value + tax, "credit_cents": 0},
            {"account_id": revenue, "debit_cents": 0, "credit_cents": given_value}]
    if tax:
        sale.append({"account_id": tax_account, "debit_cents": 0, "credit_cents": tax,
                     "memo": "Sales tax on a barter, at fair value"})
    purchase = [{"account_id": received_account, "debit_cents": received_value,
                 "credit_cents": 0},
                {"account_id": clearing, "debit_cents": 0, "credit_cents": received_value}]
    return sale, purchase, tax


def POST(request):
    identity = request.get("_identity") or {}
    roles = {str(r).split(":", 1)[-1] for r in (identity.get("roles") or [])}
    user_id = _text(identity.get("user_id"))
    if not user_id:
        return {"status": 401, "error": "Sign in to record a barter."}
    if not roles & _KEEPERS:
        return {"status": 403, "error": "Only the bookkeeper or the owner records a barter."}
    reference = _text(request.get("reference"))
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", reference):
        return {"status": 400, "error": "reference is required (letters, digits, . _ -), "
                                        "and is what makes recording it twice book nothing twice."}
    given_value = _cents(request.get("given_value_cents"))
    received_value = _cents(request.get("received_value_cents"))
    rate = _cents(request.get("tax_rate_bps") or "0")
    if not given_value or not received_value or rate is None:
        return {"status": 400, "error": "given_value_cents and received_value_cents are fair "
                                        "values in whole cents above zero; tax_rate_bps is "
                                        "whole basis points."}
    date = _text(request.get("date"))[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"status": 400, "error": "date is YYYY-MM-DD."}
    base = _base_dir()
    clearing = _setting(base, "barter.journal.clearing_account")
    revenue = _setting(base, "payments.journal.revenue_account")
    tax_account = _setting(base, "payments.journal.tax_account")
    received_account = _text(request.get("received_account"))
    needed = [key for key, value in (("barter.journal.clearing_account", clearing),
                                     ("payments.journal.revenue_account", revenue),
                                     ("payments.journal.tax_account", tax_account if rate else "x"))
              if not value]
    if needed:
        return {"status": 409, "needs_settings": needed,
                "error": f"Set {' and '.join(needed)} in app_settings; nothing was booked."}
    if not received_account:
        return {"status": 400, "error": "received_account is the account what was received "
                                        "is booked to (an expense, or an asset)."}
    missing = object_finance.accounts_missing(
        base, [a for a in (clearing, revenue, received_account, tax_account if rate else "") if a])
    if missing is object_finance.UNREADABLE:
        return {"status": 503, "error": "The chart of accounts could not be read; nothing was booked."}
    if missing:
        return {"status": 409, "error": f"Not in the chart of accounts: {', '.join(missing)}."}
    sale, purchase, tax = barter_journals(
        given_value=given_value, received_value=received_value, tax_rate_bps=rate,
        clearing=clearing, revenue=revenue, tax_account=tax_account,
        received_account=received_account)
    who = _text(request.get("counterparty"))[:120] or "a counterparty"
    out = {}
    for side, lines, what in (("sale", sale, _text(request.get("given"))),
                              ("purchase", purchase, _text(request.get("received")))):
        result = object_finance.compose_posted_journal(
            base, generated_from=f"barter/{reference}:{side}", date=date,
            description=f"Barter {reference} with {who}: {side} -- {what[:120]}",
            lines=lines, owner_id=user_id, actor=f"{ACTOR}:{user_id}", if_closed="refuse")
        if not result.get("ok"):
            return {"status": 409, "error": f"The {side} was not booked: {result.get('error')}",
                    **out}
        out[f"{side}_journal_id"] = result.get("journal_id")
    return {"status": 200, "ok": True, "reference": reference, "tax_cents": tax,
            "clearing_left_cents": given_value + tax - received_value, **out}
