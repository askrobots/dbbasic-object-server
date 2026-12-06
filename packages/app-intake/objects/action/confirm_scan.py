"""action_confirm_scan -- a person says yes, and the record is theirs.

POST {scan_id, project_id?, billable?, paid_by?, markup_bps?,
      description?, incurred_on?, amount_cents?, currency?, preview?,
      category_id?, business_purpose?, attendees?, location?}

The expense links this scan as its receipt (`receipt_scan_id`, app-finance
0.19.0) as well as naming it in `receipt_ref`, and stamps its category's
requirements itself when a category is given -- this writes below the
expenses hook, so it does what the hook would (object_expense_rules).

The one write in this whole pipeline that matters. Everything upstream --
OCR, extraction, confidence -- produced a suggestion; this creates the
real record, as a DRAFT, stamped with where it came from and with a
human's name on it.

Overrides are first-class rather than an escape hatch. Any field passed in
beats what the machine read, because the point of confirmation is that
somebody is looking at the image while they do it. A total the extractor
missed is typed in here, and that is a success of the design rather than
a failure of it: thirty seconds of typing is the cost of never posting a
confident wrong number.

`preview: true` returns the draft without writing, so the same mapping
that would be committed can be shown on screen first.

Idempotency: one scan, one record, however many times anyone clicks. The
scan carries confirmed_record once it is done, and that stamp -- not a
status flag alone -- is what a second call checks.

That stamp is written AFTER the expense, so on its own it only guards a
call that starts after another one finished. Until 2026-11-28 an attempt
that wrote the expense and then failed the scan transition (a `pending`
scan with the amount typed in: pending -> confirmed is not a legal move)
left the expense behind, and each retry booked another
(bug-reports/2026-11-28-06-14-33-CST-confirm-scan-retry-duplicate-expenses);
two overlapping clicks did the same. So the expense now carries the claim
itself: `generated_from = scans/{id}`, which expenses.json declares
`unique` (checked inside the write lock, for every writer) and read_only
(no form or API client can squat a scan's key). The order is:

1. refuse up front when the scan's status cannot move to `confirmed`
   (the schema's own transitions), so the common failure writes nothing;
2. create the expense; a UniqueConstraintError means an earlier or
   concurrent attempt already created it, and THAT expense is the one --
   it is linked, not duplicated;
3. stamp the scan. If this fails, the draft expense stays and the answer
   says so; the next attempt lands on step 2's "already there" and links it.

What was rejected: claiming the scan first (status confirmed with
expected_rev, then the expense). `confirmed` is terminal, so an expense
write that then failed would leave a scan that says confirmed pointing at
nothing, with no legal move back.

The expense it creates then rides every gate that already exists: the
approval gate (somebody OTHER than the person who spent it), the markup
stamp, the books composer, the T&M invoice generator. Intake is a new
front door onto machinery that was already there, which is the reason it
is a small object.
"""

import json
import os

import object_access
import object_collections
import object_expense_rules
import object_ids
import object_intake
import object_records
import object_schemas

ACTOR = "action_confirm_scan"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _truthy(value):
    return _text(value).lower() in ("true", "1", "yes", "on")


def _int(value, default=0):
    try:
        return int(_text(value) or default)
    except (TypeError, ValueError):
        return default


def _status_cannot_confirm(scan, base):
    """The reason this scan's status may not move to `confirmed`, or ""
    when it may (or the schema cannot say: the update itself still enforces
    the transition, and the unique key keeps a failure at one expense)."""
    current = _text(scan.get("status"))
    if not current or current == "confirmed":
        return ""
    try:
        schema = object_schemas.get_schema("scans", base_dir=base)
    except Exception:
        return ""
    for field in schema.get("fields") or []:
        if not isinstance(field, dict) or field.get("name") != "status":
            continue
        transitions = field.get("transitions")
        if not isinstance(transitions, dict):
            return ""
        targets = [entry if isinstance(entry, str) else
                   _text(entry.get("to")) if isinstance(entry, dict) else ""
                   for entry in transitions.get(current) or []]
        if "confirmed" in targets:
            return ""
        return (f"This scan cannot move from '{current}' to 'confirmed'. "
                + ("It has not been read yet; run the reader (or wait for it) "
                   "and confirm it once it is 'extracted'."
                   if current in ("pending", "processing") else
                   "Only an 'extracted' scan can be confirmed."))
    return ""


def POST(request):
    base = _base_dir()
    scan_id = _text(request.get("scan_id"))
    if not scan_id:
        return {"status": 400, "error": "scan_id is required"}

    # Only someone the scans API would let UPDATE this scan may confirm it,
    # preview it included: the preview is the scan's extraction. Asked of
    # the permission engine because this object writes server-side and is
    # the only gate (bug-reports/2026-11-28-06-14-25). Refused and missing
    # are one answer, so the action is not an existence oracle for scan ids.
    identity = request.get("_identity") or {}
    access = object_access.Access(identity, base_dir=base)
    try:
        scan = access.get("scans", scan_id, action="update")
    except Exception:
        return {"status": 404, "error": f"No such scan: {scan_id}"}
    if not scan:
        return {"status": 404, "error": f"No such scan: {scan_id}"}

    already = _text(scan.get("confirmed_record"))
    if already:
        return {"ok": True, "scan_id": scan_id, "record": already,
                "duplicate": True,
                "note": "this scan was already confirmed; one scan, one record"}

    try:
        extraction = json.loads(_text(scan.get("extracted")) or "{}")
    except (TypeError, ValueError):
        extraction = {}
    extraction = object_intake.normalize_extraction(
        extraction, engine=_text(scan.get("ocr_engine")))

    draft = object_intake.expense_draft_from(scan, extraction)
    # Anything the person typed beats anything the machine read. They have
    # the image in front of them; the extractor had a guess.
    for field in ("description", "incurred_on", "currency", "notes"):
        if _text(request.get(field)):
            draft[field] = _text(request.get(field))
    if _text(request.get("amount_cents")):
        draft["amount_cents"] = _int(request.get("amount_cents"))

    # The expense lands in the books of whoever owns the scan -- never of
    # an owner_id named in the request body, which let a caller plant an
    # expense in anybody's books.
    owner = _text(scan.get("owner_id")) or access.user_id

    expense = {
        "id": object_ids.new_uuid4(),
        "description": draft["description"],
        "incurred_on": draft["incurred_on"],
        "amount_cents": str(draft["amount_cents"]),
        "currency": draft["currency"],
        "project_id": _text(request.get("project_id")),
        "paid_by": _text(request.get("paid_by")) or "company",
        "billable": "true" if _truthy(request.get("billable", "true")) else "false",
        "receipt_ref": draft["receipt_ref"],
        "status": "draft",
        "notes": draft.get("notes", ""),
        "owner_id": owner,
        "entity_id": _text(scan.get("entity_id")),
    }
    if _text(request.get("markup_bps")):
        expense["markup_bps"] = str(_int(request.get("markup_bps")))

    # The scan IS the receipt (app-finance 0.19.0): linked as a relation,
    # not only named in receipt_ref, so the receipt requirement and the
    # audit trail can follow it. What an auditor also asks for -- category,
    # purpose, attendees, place -- is typed in here by the person holding
    # the receipt, who is the one who knows.
    expense["receipt_scan_id"] = scan_id
    for field in ("category_id", "business_purpose", "attendees", "location"):
        if _text(request.get(field)):
            expense[field] = _text(request.get(field))
    if expense.get("category_id"):
        # A storage-level writer stamps the category's requirements itself
        # (expenses' LOCKED_CHECK refuses an unstamped categorised expense
        # for every writer), with the same function the hook uses.
        try:
            # access: categories are policy every signed-in user reads; read only to stamp its requirements
            category = access.fenced_row("expense_categories", object_records.get_collection_record(
                "expense_categories", expense["category_id"], base_dir=base))
        except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
            return {"status": 400, "error": f"No expense category {expense['category_id']}."}
        except object_access.MUST_ESCAPE:
            raise
        except Exception:
            return {"status": 503, "error": "Expense categories are unreadable; try again."}
        try:
            expense.update(object_expense_rules.category_stamps(category, expense["amount_cents"]))
        except ValueError:
            pass                       # no amount yet: refused below, before anything is written
    # An app-finance older than 0.19.0 has none of those fields; sending
    # them would refuse the whole expense. Keep only what it declares.
    try:
        declared = {field.get("name") for field in
                    (object_schemas.get_schema("expenses", base_dir=base).get("fields") or [])
                    if isinstance(field, dict)}
    except Exception:
        declared = set()
    if declared:
        expense = {key: value for key, value in expense.items() if key in declared}

    # Every pointer on the expense is asked the record API's
    # relation.requires question for this caller, preview included and
    # before anything is written: project_id comes from the request, and
    # entity_id from a scan that may predate ingest's own check (or was
    # written below the record API). A record the caller may not act on
    # and a missing one get the record API's one answer.
    refusal = access.relation_refusal("expenses", expense)
    if refusal is not None:
        status, body = refusal
        return {**body, "status": status}

    if _truthy(request.get("preview")):
        return {"ok": True, "preview": True, "scan_id": scan_id,
                "would_create": {"collection": "expenses", **expense},
                "extraction": extraction}

    if expense["amount_cents"] in ("", "0"):
        return {"status": 400,
                "error": ("This document has no amount yet. The extractor did "
                          "not read one, so type it in from the image -- an "
                          "expense with no amount would post nothing and hide "
                          "a real cost.")}

    refusal = _status_cannot_confirm(scan, base)
    if refusal:
        return {"status": 409, "error": refusal}

    # The claim: one expense per scan, enforced by expenses.json's unique
    # key on generated_from inside the write lock.
    expense["generated_from"] = f"scans/{scan_id}"
    # access.get above judged the scan BEFORE the change; the scan as it
    # will be (confirmed, pointing at its expense) must be inside every
    # require rule the caller is held to as well, asked before the expense
    # is written. The write below checks the final row again (row_check).
    if not access.within_requires("update", "scans", {**scan, "status": "confirmed",
                                                      "confirmed_record": "expenses/pending"}):
        return {"status": 403, "error": ("A required condition keeps you from confirming this "
                                         "scan. Nothing was written.")}
    linked_existing = False
    try:
        # access: system write after the access check above (the scan was read for update through Access; the expense's pointers passed relation_refusal)
        object_records.create_collection_record(
            "expenses", expense, base_dir=base, actor=ACTOR,
            preserve_read_only=True, row_check=access.row_check("create", "expenses"))
    except object_records.UniqueConstraintError as exc:
        # An earlier attempt (or one running right now) created it. That
        # expense is this scan's record; booking ours too is the bug.
        expense["id"] = exc.existing_id
        linked_existing = True
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:
        return {"status": 400,
                "error": f"Could not create the expense: {str(exc)[:200]}"}

    reference = f"expenses/{expense['id']}"
    try:
        object_records.update_collection_record(
            "scans", scan_id,
            {"status": "confirmed", "confirmed_record": reference},
            base_dir=base, actor=ACTOR, row_check=access.row_check("update", "scans"))
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:
        return {"status": 409,
                "error": (f"The draft expense {expense['id']} exists, but the "
                          f"scan could not be marked confirmed: {str(exc)[:200]}. "
                          "Confirming again links that expense; it does not "
                          "create another."),
                "expense_id": expense["id"]}

    result = {"ok": True, "scan_id": scan_id, "record": reference,
              "expense_id": expense["id"], "status_of_expense": "draft",
              "note": "created as a draft; it still needs submitting and "
                      "approving by somebody else"}
    if linked_existing:
        result["duplicate"] = True
        result["note"] = ("an expense for this scan already existed (an earlier "
                          "or simultaneous confirmation); it was linked, not "
                          "created again")
    return result
