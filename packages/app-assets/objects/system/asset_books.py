"""system_asset_books -- the register reaches the books, on a schedule.

Scheduled daily (dbbasic-package.json `asset_books_daily`) and also a
HANDLES reaction to writes on the register, so a box running the change
dispatcher books a disposal the moment it is recorded. Both callers land in
object_assets, which does the work and owns idempotency: every journal
carries a generated_from marker (fixed_assets/{id}/capitalization,
asset_work/{id}, fixed_assets/{id}/depreciation/{YYYY-MM},
asset_disposals/{id}, loss_events/{id}, loss_events/{id}/recovery) that
fin_journals declares unique, so a replayed event, a second click, or the
schedule running after the on-demand action composes nothing twice.

Why daily and not monthly: a month's depreciation is booked on the first
pass after the month ends, and a daily pass is the one that cannot miss a
month because the box was down on the 1st. Most days it finds nothing to
do and writes nothing.

The trap from AGENTS.md: the scheduler calls POST and the change
dispatcher calls EVENT. Both names are bound to the same function below.
A scheduled pass (no collection in the request) books the whole register,
every owner, each journal in its asset's owner's books.
"""

import os
from datetime import date

import object_assets
import object_records

HANDLES = [
    "fixed_assets.record.created", "fixed_assets.record.updated",
    "asset_work.record.created", "asset_work.record.updated",
    "asset_disposals.record.created", "asset_disposals.record.updated",
    "loss_events.record.created", "loss_events.record.updated",
]

ACTOR = "system_asset_books"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _asset_for(base, collection, record_id):
    if collection == "fixed_assets":
        return record_id
    try:
        row = object_records.get_collection_record(collection, record_id, base_dir=base)
    except Exception:
        return ""
    return str(row.get("asset_id") or "")


def EVENT(request):
    base = _base_dir()
    today = date.today().isoformat()
    collection = str(request.get("collection") or "")
    record_id = str(request.get("record_id") or request.get("id") or "")
    try:
        if collection == "loss_events" and record_id:
            return {"ok": True, **object_assets.run_register(
                base, as_of=today, asset_ids=[], loss_event_ids=[record_id], actor=ACTOR)}
        if collection in ("fixed_assets", "asset_work", "asset_disposals") and record_id:
            asset_id = _asset_for(base, collection, record_id)
            if not asset_id:
                return {"ok": True, "skipped": "no asset for this record"}
            return {"ok": True, **object_assets.run_register(
                base, as_of=today, asset_ids=[asset_id], loss_event_ids=[], actor=ACTOR)}
        return {"ok": True, **object_assets.run_register(base, as_of=today, actor=ACTOR)}
    except Exception as exc:  # a reaction never breaks the dispatcher
        return {"ok": False, "error": str(exc)[:200]}


POST = EVENT
