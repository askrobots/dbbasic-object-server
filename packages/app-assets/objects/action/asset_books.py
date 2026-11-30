"""action_asset_books -- book the register now, or read one asset's schedule.

POST {asset_id?, loss_event_id?, as_of?}
    Runs the same pass the daily schedule runs (object_assets), for the
    asset or loss event named, or for every asset and approved loss event
    the caller may UPDATE. as_of (default today) is the last day whose
    ended months are booked; a date after today is refused -- depreciation
    is booked for months that have ended, never ahead of time. Running it
    twice books nothing twice (generated_from markers).

GET {asset_id}
    The asset's book schedule (month by month, with what is already on the
    books beside it), its tax schedule (shown, never booked), its
    improvements and repairs, and its disposal.

Who: only somebody the record API would let update the asset (or the loss
event) -- object_access asks the same engine with the same policy. A
missing record and a refused one are the same 404, so this is no oracle for
ids. The pass then writes as a trusted writer (object_records), every
schema rule, lock and locked check still applying.
"""

import os
from datetime import date

import object_access
import object_assets
import object_records

ACTOR = "action_asset_books"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _as_of(request):
    today = date.today().isoformat()
    as_of = _text(request.get("as_of"))[:10] or today
    try:
        date.fromisoformat(as_of)
    except ValueError:
        return None, {"status": 400, "error": "as_of must be a date (YYYY-MM-DD)."}
    if as_of > today:
        return None, {"status": 400, "error": ("Depreciation is booked for months that have "
                                               "ended, never ahead of time: as_of cannot be after today.")}
    return as_of, None


def POST(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity") or {}, base_dir=base)
    if not access.user_id and not access.is_admin:
        return {"status": 403, "error": "Sign in to book your fixed assets."}
    as_of, refusal = _as_of(request)
    if refusal:
        return refusal

    asset_id = _text(request.get("asset_id"))
    event_id = _text(request.get("loss_event_id"))
    try:
        if asset_id:
            if not access.get("fixed_assets", asset_id, action=object_access.UPDATE):
                return {"status": 404, "error": f"Asset not found: {asset_id}"}
            summary = object_assets.run_register(base, as_of=as_of, asset_ids=[asset_id],
                                                 loss_event_ids=[], actor=ACTOR)
        elif event_id:
            if not access.get("loss_events", event_id, action=object_access.UPDATE):
                return {"status": 404, "error": f"Loss event not found: {event_id}"}
            summary = object_assets.run_register(base, as_of=as_of, asset_ids=[],
                                                 loss_event_ids=[event_id], actor=ACTOR)
        else:
            assets = access.visible("fixed_assets", object_records.read_collection_records(
                "fixed_assets", base_dir=base), action=object_access.UPDATE)
            try:
                events = object_records.read_collection_records("loss_events", base_dir=base)
            except Exception:
                events = []
            events = access.visible("loss_events", events, action=object_access.UPDATE)
            summary = object_assets.run_register(
                base, as_of=as_of,
                asset_ids=[a["id"] for a in assets
                           if _text(a.get("status")) in ("in_service", "disposed")],
                loss_event_ids=[e["id"] for e in events if _text(e.get("status")) == "approved"],
                actor=ACTOR)
    except Exception as exc:
        return {"status": 503, "error": f"The register or the books could not be read: {str(exc)[:200]}"}
    ok = not summary.get("errors") and not any(
        r.get("errors") for r in summary["assets"] + summary["loss_events"])
    return {"status": 200, "ok": ok, **summary}


def GET(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity") or {}, base_dir=base)
    asset_id = _text(request.get("asset_id"))
    asset = access.get("fixed_assets", asset_id) if asset_id else None
    if not asset:
        return {"status": 404, "error": f"Asset not found: {asset_id}"}
    try:
        return {"status": 200, **object_assets.asset_overview(base, asset)}
    except object_assets.BooksUnavailable as exc:
        return {"status": 503, "error": str(exc)}
