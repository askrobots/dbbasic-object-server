"""action_scan_ingest -- get the paper in, fast, and get out of the way.

POST {content_base64 | text, filename?, content_type?, source?,
      category_hint?, notes?, entity_id?}

entity_id points the scan at a set of books, and is checked as the record
API checks it (scans.json: relation.requires update), before anything is
stored.

Ingest is deliberately dumb and deliberately quick. It stores the bytes,
records that a document arrived, and returns -- no OCR, no model call, no
waiting. The reason is behavioural rather than technical: capture has to
happen at the moment the paper exists, standing at a till with a phone,
and anything that makes that moment slower is a receipt that ends up in a
coat pocket instead. Reading it is the processor's problem, later.

Deduplication is by content hash and lives in the hook, so the second
photo of the same crumpled receipt lands on the scan that already exists
rather than becoming a second expense. That is the normal case, not an
edge case.

`text` is accepted alongside bytes for documents that arrive as text
already -- a forwarded email receipt, an MCP agent pasting what it read.
Same pipeline, no image, and the free extractor works on it directly.
"""

import base64
import hashlib
import os

import object_access
import object_ids
import object_records
import object_user_files

ACTOR = "action_scan_ingest"

MAX_BYTES = 50 * 1024 * 1024        # the predecessor's cap, and a sane one

SOURCES = ("web", "phone", "email", "mcp", "api")
HINTS = ("receipt", "bill", "invoice", "statement", "document", "photo")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _owner(request, base):
    """Whose scan this is: (owner, refusal).

    Over HTTP the server sets `_identity` (a client cannot), and the scan
    is the caller's. An `owner_id` in the body naming somebody else is
    refused unless the caller is an admin, the same answer the record API
    gives a create that names another owner: it used to win over the
    identity, so any signed-in user could file a scan -- and store its
    bytes -- under anybody's account. A request with no `_identity` at
    all is an in-process call, which names its owner itself.
    """
    asked = _text(request.get("owner_id"))
    if "_identity" not in request:
        return asked, None
    identity = request.get("_identity") or {}
    caller = _text(identity.get("user_id")) or _text(identity.get("id"))
    if not asked or asked == caller:
        return caller, None
    access = object_access.Access(identity, base_dir=base)
    if identity.get("auth_method") == "admin_token" or access.is_admin:
        return asked, None
    return "", {"status": 403, "code": "forbidden", "field": "owner_id",
                "error": ("owner_id names another user. A scan you send in is "
                          "yours: leave owner_id out (or send your own id). "
                          "Nothing was stored.")}


def POST(request):
    base = _base_dir()
    owner, refusal = _owner(request, base)
    if refusal:
        return refusal
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not owner:
        return {"status": 401,
                "error": "Ingest needs an owner: a scan belongs to somebody."}

    raw = request.get("content_base64")
    body = None
    if raw:
        try:
            body = base64.b64decode(_text(raw), validate=True)
        except Exception:
            return {"status": 400, "error": "content_base64 is not valid base64."}
    elif _text(request.get("text")):
        body = _text(request.get("text")).encode("utf-8")

    if not body:
        return {"status": 400,
                "error": "Nothing to ingest: send content_base64 or text."}
    if len(body) > MAX_BYTES:
        return {"status": 413,
                "error": f"Document exceeds the {MAX_BYTES // (1024 * 1024)}MB cap."}

    digest = hashlib.sha256(body).hexdigest()
    source = _text(request.get("source")) or "web"
    hint = _text(request.get("category_hint")) or "receipt"
    if source not in SOURCES:
        return {"status": 400, "error": f"source must be one of {', '.join(SOURCES)}"}
    if hint not in HINTS:
        return {"status": 400, "error": f"category_hint must be one of {', '.join(HINTS)}"}

    # The schema's unique key on content_sha256 (per owner) is the authority
    # on duplicates, inside the write lock. This read stays for what that
    # refusal cannot do: answer "already received" with the earlier scan's id
    # as a success, and keep the bytes of a re-snapped receipt from being
    # written a second time before the create is refused.
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        earlier = [row for row in object_records.read_collection_records("scans", base_dir=base)
                   if row.get("content_sha256") == digest
                   and _text(row.get("owner_id")) == owner]
        # A duplicate hidden from the caller refuses the ingest rather than
        # storing the same receipt twice.
        access.refuse_if_fenced("scans", earlier)
        # Owning the row narrows the permission engine, never replaces it: an earlier scan of theirs the engine does not let them read
        # is not answered with its id; the ingest is refused instead of
        # storing the same receipt twice. (An in-process call, with no
        # _identity, is the system naming the owner itself: no caller to ask.)
        if "_identity" in request and any(not access.can("read", "scans", row) for row in earlier):
            return {"status": 403,
                    "error": ("This document was already received, and no permission rule lets "
                              "you read that scan. Nothing was stored.")}
        for row in earlier:
            return {"ok": True, "scan_id": row["id"], "duplicate": True,
                    "status_of_scan": row.get("status"),
                    "note": "this document was already received"}
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return {"status": 503,
                "error": "Scan history unreadable; refusing to ingest against "
                         "an unknown history rather than risk a duplicate."}

    scan_id = object_ids.new_uuid4()
    file_id = f"scan-{scan_id}"
    is_text = _text(request.get("text")) and not raw
    record = {
        "id": scan_id,
        "filename": _text(request.get("filename")) or f"{hint}-{scan_id[:8]}",
        "content_type": (_text(request.get("content_type"))
                         or ("text/plain" if is_text else "application/octet-stream")),
        "size": str(len(body)),
        "content_sha256": digest,
        "file_id": file_id,
        "source": source,
        "category_hint": hint,
        "status": "pending",
        # Text that arrived as text needs no OCR pass to have text.
        "ocr_text": body.decode("utf-8", "replace") if is_text else "",
        "notes": _text(request.get("notes")),
        "owner_id": owner,
        "entity_id": _text(request.get("entity_id")),
    }

    # The pointers came from the request, and this write goes below the
    # record API, so ask its question here, before any bytes are stored:
    # entity_id requires update on the entity (scans.json), and a scan
    # pointed at somebody else's books was confirmed into an expense, and
    # then a journal, in those books. A missing entity and one the caller
    # may not see get the record API's one answer.
    refusal = access.relation_refusal("scans", record)
    if refusal:
        status, answer = refusal
        return {**answer, "status": status}
    # The caller's own scan is stricter than the allow rules, not than a
    # require: asked before any bytes are stored, and again of the stored
    # row (row_check below).
    if not access.within_requires("create", "scans", record):
        return {"status": 403, "error": ("A required condition refuses this scan. "
                                         "Nothing was stored.")}

    try:
        size = object_user_files.save_file(owner, file_id, body, base_dir=base)
    except Exception as exc:
        return {"status": 500, "error": f"Could not store the document: {str(exc)[:120]}"}
    record["size"] = str(size)

    # access: the caller's own scan: owner_id is the caller's user_id; its entity_id passed relation_refusal above
    object_records.create_collection_record(
        "scans", record,
        # file_id is read-only in the schema: only this action names the
        # bytes a scan stands for, and the processor reads nothing else.
        base_dir=base, actor=ACTOR, preserve_read_only=True,
        row_check=access.row_check("create", "scans"))

    return {"ok": True, "scan_id": scan_id, "size": size, "status_of_scan": "pending",
            "note": "stored; reading happens on the next intake pass"}
