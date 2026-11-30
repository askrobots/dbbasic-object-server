"""check_assets -- the locked checks that keep the register consistent.

Three checks, declared by the three register schemas (`locked_checks`),
decided by object_records inside the write lock for EVERY writer -- the
record API, MCP, imports, the books pass -- because each one is a fact
about other rows that a pre-write hook (advisory, HTTP only) could not
hold still:

ASSET_CHECK (fixed_assets.asset_state): an asset becomes `disposed` only
  when its disposal is on the books. Status is an enum with transitions,
  and `in_service -> disposed` has to be a legal move for the books pass to
  make it -- which, without this check, would let anybody with update on
  the row declare a van gone with no disposal, no gain or loss and no
  evidence, and stop its depreciation.

WORK_CHECK (asset_work.work_fits_asset): work is recorded against an asset
  that is in service, dated inside its service life (not before it went
  into service, not after it was disposed of, not in the future), and the
  rule of thumb named agrees with the treatment -- an "improvement" resting
  on routine maintenance, or a "repair" resting on a betterment, is a
  decision that contradicts its own reason, and the books would carry
  whichever half was wrong.

DISPOSAL_CHECK (asset_disposals.disposal_fits_asset): an asset is disposed
  of once it is in service, on a date inside its life (not in the future:
  a disposal is a fact, not a plan), and not before work already recorded
  against it.

All three share the `assets` lock (they read each other's collections).
A read that fails raises, which the platform answers 503 and writes
nothing: an unreadable register is not an empty one.
"""

from datetime import date

import object_records

IMPROVEMENT_BASES = {"betterment", "restoration", "adaptation", "other"}
REPAIR_BASES = {"routine_maintenance", "de_minimis", "other"}


def _text(value):
    return str(value if value is not None else "").strip()


def _refuse(message):
    return {"error": message, "status": 409}


def _base(request):
    return request.get("base_dir") or "data"


def ASSET_CHECK(request):
    action = request.get("action")
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}
    existing = request.get("existing") or {}
    if _text(record.get("status")) != "disposed":
        return None
    if action == "create":
        return _refuse("An asset is registered as draft or in_service. It becomes disposed "
                       "when its disposal is posted.")
    if _text(existing.get("status")) == "disposed":
        return None
    asset_id = _text(record.get("id"))
    rows = object_records.read_collection_records("asset_disposals", base_dir=_base(request))
    if any(_text(row.get("asset_id")) == asset_id and _text(row.get("status")) == "posted"
           for row in rows):
        return None
    return _refuse("An asset becomes disposed when its disposal is posted: record the sale, "
                   "scrapping, theft or casualty as an asset disposal and run the books.")


def _asset(request, asset_id):
    return object_records.get_collection_record("fixed_assets", asset_id, base_dir=_base(request))


def WORK_CHECK(request):
    action = request.get("action")
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}
    treatment, basis = _text(record.get("treatment")), _text(record.get("basis"))
    if treatment == "improvement" and basis not in IMPROVEMENT_BASES:
        return _refuse(f"An improvement rests on a betterment, a restoration or an adaptation "
                       f"(or 'other', with the reason); '{basis}' points to a repair.")
    if treatment == "repair" and basis not in REPAIR_BASES:
        return _refuse(f"A repair rests on routine maintenance or the de minimis safe harbor "
                       f"(or 'other', with the reason); '{basis}' points to an improvement.")

    asset = _asset(request, _text(record.get("asset_id")))
    status = _text(asset.get("status"))
    if status == "draft":
        return _refuse("This asset is not in service yet. Money spent getting it ready for use "
                       "is part of its cost: add it to the cost basis instead.")
    if status == "disposed":
        return _refuse("This asset has been disposed of; nothing more is spent on it.")
    performed_on = _text(record.get("performed_on"))[:10]
    in_service = _text(asset.get("placed_in_service_on"))[:10]
    if in_service and performed_on < in_service:
        return _refuse(f"The work is dated {performed_on}, before the asset went into service "
                       f"on {in_service}.")
    if performed_on > date.today().isoformat():
        return _refuse("Work is recorded once it has been done, not before.")
    for row in object_records.read_collection_records("asset_disposals", base_dir=_base(request)):
        if _text(row.get("asset_id")) == _text(asset.get("id")):
            disposed_on = _text(row.get("disposed_on"))[:10]
            if disposed_on and performed_on > disposed_on:
                return _refuse(f"The asset was disposed of on {disposed_on}; this work is dated after it.")
    return None


def DISPOSAL_CHECK(request):
    action = request.get("action")
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}
    asset = _asset(request, _text(record.get("asset_id")))
    if _text(asset.get("status")) != "in_service":
        return _refuse("Only an asset in service can be disposed of (a draft was never on the "
                       "books; a disposed one already left them).")
    disposed_on = _text(record.get("disposed_on"))[:10]
    in_service = _text(asset.get("placed_in_service_on"))[:10]
    if in_service and disposed_on < in_service:
        return _refuse(f"The disposal is dated {disposed_on}, before the asset went into service "
                       f"on {in_service}.")
    if disposed_on > date.today().isoformat():
        return _refuse("A disposal is recorded once it has happened, not before.")
    for row in object_records.read_collection_records("asset_work", base_dir=_base(request)):
        if (_text(row.get("asset_id")) == _text(asset.get("id"))
                and _text(row.get("performed_on"))[:10] > disposed_on):
            return _refuse(f"Work on this asset is recorded on {_text(row.get('performed_on'))[:10]}, "
                           f"after the disposal date {disposed_on}.")
    return None
