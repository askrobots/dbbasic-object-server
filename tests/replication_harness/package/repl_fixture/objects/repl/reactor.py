"""A record handler with a side effect outside the database (S11): each
created repl_notes record gets one repl_reactions row and one queued email.
It runs only where change dispatch is on (DBBASIC_ENABLE_CHANGE_DISPATCH),
which only S11 turns on. Counting rows per source shows whether a write's
reaction ran zero, one or two times across a promotion."""

import os

import object_email
import object_records

HANDLES = ["repl_notes.record.created"]


def EVENT(request):
    action = str(request.get("action") or "")
    if action not in ("create", "created"):
        return {"ok": True, "skipped": action}
    record_id = str(request.get("record_id") or request.get("id") or "")
    base = os.environ.get("DBBASIC_DATA_DIR", "data")
    object_records.create_collection_record(
        "repl_reactions", {"source": record_id, "box": os.environ.get("HOSTNAME", "")},
        base_dir=base, actor="repl_reactor")
    object_email.enqueue("ops@example.org", f"note {record_id}", f"note {record_id} was created",
                         source_object_id="repl_reactor", base_dir=base)
    return {"ok": True}
