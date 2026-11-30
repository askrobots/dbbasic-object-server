"""action_record_contra_cogs -- book scrap proceeds and vendor rebates as
reductions of cost of goods sold, not as income.

POST {"kind": "scrap" | "rebate", "reference": "SCRAP-12", "date": "2026-11-30",
      "amount_cents": 1800, "description": "Used fryer oil to the renderer",
      "debit_account": "<optional: where the money is; default the cash account>"}

**Decision 6 (owner, 2026-11-30).** Scrap and vendor rebates are contra-COGS.
Money from selling the kitchen's used oil or trimmings, and a supplier's
volume rebate, are both the cost of what was sold coming back down -- booked
as income they inflate revenue and gross margin and leave cost of goods
overstated by exactly as much. So each is a credit to its own contra-COGS
account (inventory.journal.scrap_sales_account,
inventory.journal.vendor_rebates_account: expense-type accounts that carry a
credit balance, so the income statement nets them against cost of goods):

    DR debit_account (cash by default: payments.journal.cash_account; a
       rebate taken off a supplier's bill names the payable account)
    CR Scrap Sales / Vendor Rebates (contra-COGS)

Idempotent by reference (contra_cogs/<kind>/<reference>). Only the books'
keepers run this (role:finance, role:owner; admins). An unmapped account
refuses with the setting to set.
"""

import os
import re

import object_finance
import object_records

ACTOR = "action_record_contra_cogs"
_KEEPERS = {"admin", "finance", "owner"}
ACCOUNT_KEYS = {"scrap": "inventory.journal.scrap_sales_account",
                "rebate": "inventory.journal.vendor_rebates_account"}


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


def POST(request):
    identity = request.get("_identity") or {}
    roles = {str(r).split(":", 1)[-1] for r in (identity.get("roles") or [])}
    user_id = _text(identity.get("user_id"))
    if not user_id:
        return {"status": 401, "error": "Sign in to record this."}
    if not roles & _KEEPERS:
        return {"status": 403, "error": "Only the bookkeeper or the owner records this."}
    kind = _text(request.get("kind"))
    if kind not in ACCOUNT_KEYS:
        return {"status": 400, "error": "kind is scrap or rebate."}
    reference = _text(request.get("reference"))
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", reference):
        return {"status": 400, "error": "reference is required (letters, digits, . _ -)."}
    amount = _text(request.get("amount_cents"))
    if not re.fullmatch(r"\d+", amount) or int(amount) <= 0:
        return {"status": 400, "error": "amount_cents is a whole number of cents above zero."}
    date = _text(request.get("date"))[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"status": 400, "error": "date is YYYY-MM-DD."}
    base = _base_dir()
    contra = _setting(base, ACCOUNT_KEYS[kind])
    debit = _text(request.get("debit_account")) or _setting(base, "payments.journal.cash_account")
    needed = [key for key, value in ((ACCOUNT_KEYS[kind], contra),
                                     ("payments.journal.cash_account", debit)) if not value]
    if needed:
        return {"status": 409, "needs_settings": needed,
                "error": f"Set {' and '.join(needed)} in app_settings; nothing was booked."}
    missing = object_finance.accounts_missing(base, [contra, debit])
    if missing is object_finance.UNREADABLE:
        return {"status": 503, "error": "The chart of accounts could not be read; nothing was booked."}
    if missing:
        return {"status": 409, "error": f"Not in the chart of accounts: {', '.join(missing)}."}
    result = object_finance.compose_posted_journal(
        base, generated_from=f"contra_cogs/{kind}/{reference}", date=date,
        description=(f"{'Scrap sold' if kind == 'scrap' else 'Vendor rebate'} {reference}: "
                     f"{_text(request.get('description'))[:160]}"),
        lines=[{"account_id": debit, "debit_cents": int(amount), "credit_cents": 0},
               {"account_id": contra, "debit_cents": 0, "credit_cents": int(amount),
                "memo": "Contra cost of goods sold"}],
        owner_id=user_id, actor=f"{ACTOR}:{user_id}", if_closed="refuse")
    if not result.get("ok"):
        return {"status": 409, "error": f"Not booked: {result.get('error')}"}
    return {"status": 200, "ok": True, "kind": kind, "reference": reference,
            "journal_id": result.get("journal_id"), "skipped": result.get("skipped", "")}
