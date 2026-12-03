"""action_counter_history -- the change history of the shop's sales, for the
shift lead or manager who has to answer for it.

POST {"collection": "order_lines", "record_id": "..."}   one record's history
POST {"collection": "refunds", "limit": 50}               the collection's latest

**What was wrong (Corner Cup, a Haiku simulation of a counter cafe).** The
change log (object_record_changes) already said who changed what and when,
but it was readable only through /admin/... with the admin token, so a
manager asking "who turned this soup into a salad?" had to borrow the
owner's credentials, and the entries never said WHY. The reason now
travels with the write (X-DBBASIC-Change-Reason on an HTTP write; the
counter actions set their own: "void (customer_error): changed mind") and
is the entry's message.

**What it shows.** Only these collections (the sale and its corrections):
SHOP_COLLECTIONS below. Only entries for records the permission engine lets
the caller READ, judged on the record as it stands now or, for a deleted
one, as it last stood -- the same rows the records API would show them, so
the history is not a side door to a record they could not open. Execute is
granted to shift leads, managers and the owner; a cashier reads the records
themselves but not their history. The admin routes are unchanged.
"""

from __future__ import annotations

import os

import object_access
import object_corrections
import object_record_changes
import object_records

SHOP_COLLECTIONS = ("orders", "order_lines", "invoices", "invoice_lines", "payments",
                    "refunds", "disputes", "goodwill", "remakes", "waste_logs",
                    "counter_approvals", "correction_reasons")
FIELDS = ("change_id", "timestamp", "record_id", "action", "actor", "message",
          "changed_fields", "before", "after")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _readable_entry(access, collection, entry):
    """The entry with only the fields the caller may read: a snapshot is cut
    down by the same rule and schema redaction the records API applies, a
    snapshot of a row the caller may not read at that moment is shown empty,
    and a field they cannot read is not listed as changed (its name and the
    fact it changed are as hidden as its value)."""
    shown = {k: entry.get(k) for k in FIELDS}
    try:
        enforcing = object_access.enforcement_enabled()
    except Exception:  # noqa: BLE001 - mode unknown: redact
        enforcing = True
    if not enforcing:
        return shown     # the records API serves the caller whole rows too
    visible = set()
    for key in ("before", "after"):
        snapshot = entry.get(key)
        view = (access.readable(collection, snapshot) if isinstance(snapshot, dict) else None) or {}
        shown[key] = view if isinstance(snapshot, dict) else snapshot
        visible.update(view)
    changed = entry.get("changed_fields")
    shown["changed_fields"] = [f for f in changed if f in visible] if isinstance(changed, list) else []
    return shown


def POST(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to read the history."}
    staff = object_corrections.staff_refusal(access, "action_counter_history", doing="read the counter history")
    if staff:
        return staff
    collection = text(request.get("collection"))
    if collection not in SHOP_COLLECTIONS:
        return {"status": 400, "error": ("collection is one of: " + ", ".join(SHOP_COLLECTIONS) + ".")}
    record_id = text(request.get("record_id"))
    try:
        limit = max(1, min(500, int(text(request.get("limit")) or "100")))
    except ValueError:
        limit = 100
    try:
        page = object_record_changes.list_record_changes(
            collection, record_id=record_id or None, base_dir=base, limit=limit)
    except Exception as exc:  # noqa: BLE001
        return {"status": 404, "error": f"No history for that: {str(exc)[:120]}"}

    current = {}
    shown = []
    for entry in page.get("changes") or []:
        rid = text(entry.get("record_id"))
        if rid not in current:
            # access: the row is only used to ask access.can below whether the caller may read it
            try:
                current[rid] = object_records.get_collection_record(collection, rid, base_dir=base)
            except Exception:  # noqa: BLE001 -- deleted: judge by its last snapshot
                current[rid] = None
        row = current[rid] or entry.get("after") or entry.get("before") or {}
        if not access.can("read", collection, row):
            continue
        shown.append(_readable_entry(access, collection, entry))
    return {"status": 200, "ok": True, "collection": collection, "record_id": record_id,
            "changes": shown}
