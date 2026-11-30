"""Pre-write hook for expenses: the gate between spending and the books.

The same shape as hook_time_logs, because it is the same problem --
somebody other than the person who incurred the cost has to say yes
before it becomes a journal entry or a line on a client's bill.

One difference from time, and it matters: approval here does NOT require
the expense to be billable. Unbillable time is simply not billed;
unbillable spending still left the bank account, still belongs in the
ledger, and still has to be approved by somebody. Refusing to approve it
would leave real money unrecorded, which is a worse failure than an
unbilled hour.

Approval stamps the markup and the billable amount (docs/logic-decisions.md
#1), so re-running a bill can never apply this quarter's markup policy to
last quarter's approved costs. After that the expense is frozen -- a
mistake is corrected by a compensating entry or a credit, never by
editing the record of what was spent (#5, #8). The freeze is the schema's
`locked_when` (approved and billed; status, invoice_id, notes and
receipt_ref may still move), checked inside the write lock for every
writer and on delete; `transitions` leaves billed terminal; `amount_cents`
declares `validation.min` 1 and `incurred_on` is `required`, so the hook no
longer carries a copy of those either. The journal itself is a
REACTION and lives in system_expense_books (#6), not here: a books
mapping that is not configured yet must never block somebody from
recording that they bought a plane ticket.

Substantiation (app-finance 0.19.0). An expense names a category, and the
category says what an auditor will ask for: a business purpose, the people
who were there, a receipt over some amount, and how much of it is
deductible. Three placements were weighed:

- `required_when` alone cannot read another collection, so it cannot say
  "required when the CATEGORY says so".
- A hook alone is advisory (it runs before the write lock) and is skipped by
  every storage-level writer: confirm_scan, the mileage handler, imports.
- A locked check alone can refuse but not fill anything in, so every client
  would have to compute the deductible share itself.

So the three are layered, each doing the part only it can. This hook
STAMPS what the category says onto the expense (receipt_required,
purpose_required, attendees_required, deductible_bps, deductible_cents) on
any write that changes the category or the amount and on the moves into
submitted and approved. `required_when` on the schema turns the stamped
flags into refusals while the expense is submitted, approved or billed --
declared, for every writer. And LOCKED_CHECK below, inside the write lock
and for every writer, refuses stamps that disagree with the category at
that moment, so nobody can submit a client dinner stamped "no attendees
required" by writing below this hook. Both call
object_expense_rules.category_stamps, so the early answer and the locked
one are one function. The stamps are point-in-time (#1): once approved
they are frozen with the rest of the record, and a category edited next
year restates nothing.
"""

import os
from datetime import datetime, timezone

import object_collections
import object_expense_rules as rules
import object_rates
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _truthy(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _int(value):
    try:
        return int(str(value or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _setting(base, key, default=""):
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and str(row.get("value") or "").strip():
                return row["value"].strip()
    except Exception:
        pass
    return default


def _category(base, category_id):
    """The category row, None when there is no such row (or no categories
    collection at all, which is a fact, not an unknown). Raises when the
    collection cannot be read: an unread category is not "no requirements"."""
    try:
        return object_records.get_collection_record(
            "expense_categories", category_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
        return None


def _inactive_choice(category, existing, category_id):
    changed = existing is None or rules.text(existing.get("category_id")) != category_id
    return changed and not rules.truthy(rules.text(category.get("active")) or "true")


def _stamp(record, existing, base):
    """(record with the category's stamps, None) or (None, refusal)."""
    if not rules.stamps_are_judged(record, existing):
        return record, None
    category_id = rules.text(record.get("category_id"))
    if not category_id:
        return {**record, **rules.blank_stamps()}, None
    try:
        category = _category(base, category_id)
    except Exception:
        return None, {"error": "Expense categories are unreadable; refusing to judge "
                               "this expense against unknown requirements.", "status": 503}
    if category is None:
        return record, None            # the relation check answers "missing record"
    if _inactive_choice(category, existing, category_id):
        return None, {"error": f"The category {category.get('name') or category_id} is no "
                               "longer in use. Choose another.", "status": 409}
    try:
        stamps = rules.category_stamps(category, record.get("amount_cents"))
    except ValueError:
        return record, None            # validation names a bad amount; the check a bad category
    return {**record, **stamps}, None


def LOCKED_CHECK(request):
    """category_stamps: inside the write lock, for every writer. The
    expense's stamps must be what its category says now, whenever they are
    judged (a create; a change of category, amount or stamp; a move into
    submitted or approved). No category: every stamp blank. A category
    collection that cannot be read raises (503, nothing written)."""
    record = request.get("record") or {}
    existing = request.get("existing") if request.get("action") == "update" else None
    if not rules.stamps_are_judged(record, existing):
        return None
    base = request.get("base_dir") or _base_dir()
    category_id = rules.text(record.get("category_id"))
    category = None
    if category_id:
        category = _category(base, category_id)
        if category is None:
            return {"error": f"No expense category {category_id}.", "status": 409}
        if _inactive_choice(category, existing, category_id):
            return {"error": f"The category {category.get('name') or category_id} is no "
                             "longer in use.", "status": 409}
    try:
        mismatch = rules.stamp_mismatch(record, category)
    except ValueError as exc:
        return {"error": f"This expense cannot be judged against its category: {exc}.",
                "status": 409}
    if mismatch:
        return {"error": ("This expense's substantiation stamps do not match its category: "
                          f"{mismatch}. They are stamped from the category when the expense "
                          "is written through the record API; a writer below it stamps them "
                          "with object_expense_rules.category_stamps."), "status": 409}
    return None


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update"):
        # Same guard, same reason, as hook_time_logs: asked about a delete,
        # the rules below mistook an approved expense for one being
        # approved and answered with the self-approval refusal or a markup
        # stamp. This hook takes no position on a delete; whether an
        # approved or billed expense may be deleted is the schema's
        # `locked_when` (it may not).
        return None
    record = dict(request.get("record") or {})
    existing = request.get("existing") or {}
    subject = request.get("subject") or {}
    actor = str(subject.get("user_id") or "")

    was = str(existing.get("status") or "") if action == "update" else ""
    now = str(record.get("status") or existing.get("status") or "draft")
    merged = {**existing, **record}

    stamped, refusal = _stamp(merged, existing if action == "update" else None, _base_dir())
    if refusal:
        return refusal
    stamped_fields = {name: stamped[name] for name in rules.STAMP_FIELDS
                      if rules.text(stamped.get(name)) != rules.text(merged.get(name))}
    record.update(stamped_fields)
    merged.update(stamped_fields)

    # --- approving -------------------------------------------------------
    if now == "approved" and was != "approved":
        owner = str(merged.get("owner_id") or "")
        if actor and owner and actor == owner:
            return {"error": ("Expenses are approved by somebody other than the "
                              "person who incurred them. Approving your own "
                              "spending is not an approval."), "status": 403}

        base = _base_dir()
        markup = merged.get("markup_bps")
        if markup in (None, ""):
            markup = _setting(base, "billing.expense_markup_bps", "0")
        markup_bps = _int(markup)
        amount = _int(merged.get("amount_cents"))

        record["markup_bps"] = str(markup_bps)
        record["billable_amount_cents"] = str(
            object_rates.with_markup(amount, markup_bps)
            if _truthy(merged.get("billable")) else 0)
        record["approved_by"] = actor
        record["approved_at"] = datetime.now(timezone.utc).isoformat()
        return {"record": record}

    if stamped_fields:
        return {"record": record}
    return None
