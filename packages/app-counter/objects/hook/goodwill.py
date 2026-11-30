"""hook_goodwill -- a goodwill record cites a reason the shop lists, and
says what the customer was told.

A gate, so it only refuses or stamps (docs/logic-decisions.md #6): the
reason code must be a correction_reasons code that applies to goodwill
(data a manager extends, so a typo is refused with the list rather than
stored as a reason nobody can count); customer_wording is filled from the
reason's wording when the person left it blank, so every goodwill row says
what the customer heard. Who may give goodwill at all is the permission
rules' (shift lead, manager, owner create), and the approver is the row's
owner, which the server stamps.

Fails closed: reason codes that cannot be read refuse the write (503)
rather than letting an unchecked code through.
"""

from __future__ import annotations

import os

import object_collections
import object_corrections
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def BEFORE_WRITE(request):
    action = object_corrections.text(request.get("action"))
    if action != "create":
        return None
    record = dict(request.get("record") or {})
    try:
        reasons = object_records.read_collection_records("correction_reasons", base_dir=_base_dir())
    except object_collections.CollectionNotFoundError:
        reasons = []
    except Exception:
        return {"status": 503, "error": "Reason codes could not be read; nothing was recorded."}
    reason, why = object_corrections.find_reason(reasons, record.get("reason_code"), "goodwill")
    if reason is None:
        return {"status": 422, "error": why}
    if not object_corrections.text(record.get("customer_wording")):
        record["customer_wording"] = object_corrections.text(reason.get("customer_wording"))
    return {"record": record}
