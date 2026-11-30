"""hook_loss_events -- who reported a loss, who approved it, and that they differ.

Two layers, because the two questions are different:

BEFORE_WRITE (the record API, MCP): the only place that knows who is
writing. It stamps `reported_by` from the signed-in user when a loss is
recorded, and `approved_by` / `approved_at` when it is approved, so neither
is ever typed; it refuses an edit to either stamp; and it refuses the
reporter's own approval. Same shape as hook_expenses: approving your own
loss is not an approval -- the person who reports a theft is the person a
second pair of eyes exists for.

LOCKED_CHECK (loss_events.approval, every writer, inside the write lock):
an approved row names an approver and a reporter and they are not the same
person. The hook cannot hold this for a storage-level writer (an import, a
script, action_apply_count's own loss events) and a check that only the
HTTP path ran would be a rule with a back door. The check never asks who
is writing -- it states a fact about the row.
"""

from datetime import datetime, timezone


def _text(value):
    return str(value if value is not None else "").strip()


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update"):
        return None  # deleting an approved loss is the schema's locked_when (refused)
    record = dict(request.get("record") or {})
    existing = request.get("existing") or {}
    actor = _text((request.get("subject") or {}).get("user_id"))

    if action == "create":
        if not actor:
            return {"error": "A loss is reported by a signed-in person.", "status": 403}
        if _text(record.get("status")) not in ("", "reported"):
            return {"error": ("A loss is reported first, then approved by somebody other "
                              "than the person who reported it."), "status": 400}
        record["reported_by"] = actor
        record["approved_by"] = ""
        record["approved_at"] = ""
        return {"record": record}

    for stamp in ("reported_by", "approved_by", "approved_at"):
        if _text(record.get(stamp)) != _text(existing.get(stamp)) and not (
                stamp != "reported_by" and _text(record.get("status")) == "approved"
                and _text(existing.get("status")) != "approved"):
            return {"error": f"{stamp} is stamped by the server, never typed.", "status": 400}

    if _text(record.get("status")) == "approved" and _text(existing.get("status")) != "approved":
        reporter = _text(existing.get("reported_by"))
        if not actor:
            return {"error": "A loss is approved by a signed-in person.", "status": 403}
        if actor == reporter:
            return {"error": ("Losses are approved by somebody other than the person who "
                              "reported them. Approving your own report is not an approval."),
                    "status": 403}
        record["approved_by"] = actor
        record["approved_at"] = datetime.now(timezone.utc).isoformat()
        return {"record": record}
    return None


def LOCKED_CHECK(request):
    if request.get("action") not in ("create", "update"):
        return None
    record = request.get("record") or {}
    if _text(record.get("status")) != "approved":
        return None
    reporter, approver = _text(record.get("reported_by")), _text(record.get("approved_by"))
    if not reporter or not approver:
        return {"error": "An approved loss names who reported it and who approved it.",
                "status": 409}
    if reporter == approver:
        return {"error": "A loss is approved by somebody other than the person who reported it.",
                "status": 409}
    return None
