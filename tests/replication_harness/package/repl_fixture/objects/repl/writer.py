"""A system object that writes one record: what a sandboxed user object
reaches through the composer (_runtime.load_object) to write data."""

import os

import object_records

# A user object may call this one (object composition, docs/runtime-contract.md).
USER_CALLABLE = True


def POST(request):
    record_id = str(request.get("id") or "")
    row = object_records.create_collection_record(
        "repl_notes", {"id": record_id, "title": "via a sandboxed user object", "writer": "sandbox"},
        base_dir=os.environ.get("DBBASIC_DATA_DIR", "data"), actor="repl_writer")
    return {"status": "ok", "id": row["id"]}
