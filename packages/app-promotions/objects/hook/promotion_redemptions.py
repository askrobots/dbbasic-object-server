"""The promotion caps, decided inside the write lock.

Checkout's gate (object_promotions.blockers) reads the redemption log and
refuses a used-up code, but a read before the write is advisory: twenty
shoppers arriving together all read "0 of 1 used" and all got the
discount. This is the same rule, run by object_records itself holding the
`promotion_redemptions` check lock and the collection's file lock, for
every writer (schema promotion_redemptions.json `locked_checks`). The
verdict is object_promotions.capacity_blockers -- the function the early
gate also calls -- so the two cannot disagree.

Read-only by contract; fails closed (an unreadable log or promotion is
503, never "nothing used").
"""

import os

import object_promotions
import object_records


def BEFORE_WRITE(request):
    """The early, advisory answer: the same verdict, before the lock, so an
    API writer gets a clean refusal without queueing for it. The locked
    check below is what is atomic."""
    if request.get("action") != "create":
        return None
    return _verdict(request.get("record") or {},
                    os.environ.get("DBBASIC_DATA_DIR", "data"))


def LOCKED_CHECK(request):
    if request.get("action") != "create":
        return None
    return _verdict(request.get("record") or {}, request.get("base_dir"))


def _verdict(record, base):
    promotion_id = str(record.get("promotion_id") or "").strip()
    if not promotion_id:
        return None
    try:
        promo = object_records.get_collection_record(
            "promotions", promotion_id, base_dir=base)
    except object_records.RecordNotFoundError:
        # A redemption naming a promotion that does not exist is the
        # relation check's business, not a cap's.
        return None
    except Exception:  # noqa: BLE001
        return {"error": "The promotion cannot be read, so its limits cannot be "
                         "counted; nothing was recorded.", "status": 503}
    try:
        redemptions = object_records.read_collection_records(
            "promotion_redemptions", base_dir=base)
    except Exception:  # noqa: BLE001
        return {"error": "The redemption log cannot be read, so the code's "
                         "limits cannot be counted; nothing was recorded.",
                "status": 503}
    reasons = object_promotions.capacity_blockers(
        promo, record.get("customer_email"), redemptions)
    if reasons:
        return {"error": " ".join(reasons), "status": 409}
    return None
