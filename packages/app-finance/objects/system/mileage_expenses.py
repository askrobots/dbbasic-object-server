"""system_mileage_expenses -- HANDLES mileage_logs writes; owes the driver.

An approved trip in a PERSONAL vehicle becomes one expense:

    amount         the reimbursement stamped on the log at approval
    paid_by        personal (the business owes the driver; system_expense_books
                   credits the reimbursable liability when it books it)
    category       the mileage category (setting expenses.mileage_category_id,
                   default the seeded expcat_mileage), stamped as the hook would
    status         approved, approved_by/at copied from the log: the log WAS
                   the approval, by somebody other than the driver, and a
                   second approval of the same miles would be a ritual
    generated_from mileage_logs/{id}, unique on expenses -- so a replayed
                   event, or the HTTP dispatch and the change-log replay both
                   delivering it, books nothing twice (docs/logic-decisions.md #7)

A trip in a BUSINESS vehicle reimburses nothing (the business already pays
its costs) and creates nothing. Rejecting an approved log rejects the
expense it created, so the books reverse; an expense already billed is left
and the answer says so (mileage is created unbillable, so that is a hand
edit somebody made).

Why a reaction and not part of the approval (#6): the approval is a gate
on the log; creating the expense is a consequence of the gate passing. A
category that is not configured must not stop a manager approving a trip
-- it skips with the reason, and the log stands.

The expense this writes is a storage-level write, so the HTTP dispatcher
never sees it; its journal is posted by system_expense_books when the
change-log replay (DBBASIC_ENABLE_CHANGE_DISPATCH) delivers the expense's
own `created` event -- the dispatch docs/logic-decisions.md #9 says the
third storage-level writer must use instead of composing the journal
itself. Both are idempotent by their markers.
"""

import os

import object_collections
import object_expense_rules as rules
import object_ids
import object_records

HANDLES = [
    "mileage_logs.record.created",
    "mileage_logs.record.updated",
]

ACTOR = "system_mileage_expenses"
DEFAULT_CATEGORY = "expcat_mileage"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        rows = object_records.read_collection_records_where("app_settings", "key", key, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return default
    for row in rows:
        if rules.text(row.get("value")):
            return rules.text(row.get("value"))
    return default


def _log_for(request, base):
    record_id = rules.text(request.get("record_id") or request.get("id")
                           or (request.get("record") or {}).get("id"))
    if not record_id:
        return None
    try:
        return object_records.get_collection_record("mileage_logs", record_id, base_dir=base)
    except object_records.RecordNotFoundError:
        return None


def _generated(base, marker):
    rows = object_records.read_collection_records_where("expenses", "generated_from", marker, base_dir=base)
    return rows[0] if rows else None


def _reject(base, marker):
    expense = _generated(base, marker)
    if expense is None:
        return {"ok": True, "skipped": "no expense was created for this trip"}
    status = rules.text(expense.get("status"))
    if status == "rejected":
        return {"ok": True, "skipped": "its expense is already rejected", "expense_id": expense["id"]}
    if status != "approved":
        return {"ok": False, "error": (f"The trip was rejected but its expense {expense['id']} is "
                                       f"{status}; correct it by hand.")}
    object_records.update_collection_record(
        "expenses", expense["id"], {"status": "rejected",
                                    "notes": (rules.text(expense.get("notes")) +
                                              " Rejected with its mileage log.").strip()},
        base_dir=base, actor=ACTOR)
    return {"ok": True, "rejected": expense["id"]}


def EVENT(request):
    base = _base_dir()
    log = _log_for(request, base)
    if not log:
        return {"ok": True, "skipped": "no mileage log in the event"}
    marker = f"mileage_logs/{log['id']}"
    status = rules.text(log.get("status"))
    if status == "rejected":
        return _reject(base, marker)
    if status != "approved":
        return {"ok": True, "skipped": "not approved"}

    owed = rules.whole(log.get("reimbursement_cents"), field="reimbursement_cents")
    if owed <= 0:
        return {"ok": True, "skipped": "nothing to reimburse (a business vehicle, or zero miles)"}
    already = _generated(base, marker)
    if already is not None:
        return {"ok": True, "skipped": "already created", "expense_id": already["id"]}

    category_id = _setting(base, "expenses.mileage_category_id", DEFAULT_CATEGORY)
    try:
        category = object_records.get_collection_record("expense_categories", category_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
        return {"ok": True, "skipped": f"mileage category {category_id} not found",
                "needs": ["expenses.mileage_category_id"]}

    rate = rules.text(log.get("rate_hundredths_cent"))
    cents_per_mile = f"{int(rate) // 100}.{int(rate) % 100:02d}" if rate.isdigit() else rate
    expense = {
        "id": object_ids.new_uuid4(),
        "description": (f"Mileage {rules.text(log.get('trip_date'))}: {rules.text(log.get('from_place'))} "
                        f"to {rules.text(log.get('to_place'))}, {rules.text(log.get('miles'))} mi "
                        f"at {cents_per_mile} cents/mi")[:300],
        "incurred_on": rules.text(log.get("trip_date")),
        "amount_cents": str(owed),
        "currency": "USD",
        "paid_by": "personal",
        "billable": "false",
        "markup_bps": "0",
        "billable_amount_cents": "0",
        "status": "approved",
        "approved_by": rules.text(log.get("approved_by")),
        "approved_at": rules.text(log.get("approved_at")),
        "category_id": category_id,
        "business_purpose": rules.text(log.get("business_purpose")),
        "location": f"{rules.text(log.get('from_place'))} to {rules.text(log.get('to_place'))}"[:200],
        "notes": f"Created from mileage log {log['id']} when it was approved.",
        "owner_id": rules.text(log.get("owner_id")),
        "generated_from": marker,
        **rules.category_stamps(category, str(owed)),
    }
    try:
        object_records.create_collection_record(
            "expenses", expense, base_dir=base, actor=ACTOR, preserve_read_only=True)
    except object_records.UniqueConstraintError as exc:
        return {"ok": True, "skipped": "already created", "expense_id": exc.existing_id}
    return {"ok": True, "expense_id": expense["id"], "amount_cents": owed}


# The change dispatcher calls EVENT; POST lets an operator poke it by hand.
POST = EVENT
