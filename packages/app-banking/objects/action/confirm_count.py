"""action_confirm_count -- the named witness confirms a count, from their own sign-in.

GET                               the counts awaiting the caller's confirmation
POST {count_id, counted_minor}    confirm (same figure) or dispute (another one)

action_record_count lets the person counting a till name a second person
as witness. Naming somebody is a claim, not an attestation: a closer who
pockets cash and types a colleague's name would otherwise produce a
"witnessed" shortage that implicates the colleague. So the count stays
`witness_status: named` -- rated as self-certified, and an account that
requires a second attestor reports that requirement unmet -- until the
person named answers here:

- Only the named witness, signed in as themselves, can answer. Not the
  counter, not a third user, not an admin acting for them: an approval
  somebody else can give on your behalf is not yours. The admin token is
  nobody's sign-in and is refused.
- They state the figure they counted. It must equal the recorded one to
  confirm. A different figure is recorded as a refusal to confirm
  (`disputed`, with the figure they gave in witness_stated_minor), and
  the answer does not tell them the recorded figure.
- They answer once. A confirmed or disputed count is not answered again;
  a disagreement is settled by counting again, which is a new record.

The GET listing is how the witness finds what is waiting for them: their
own pending counts, with the account, date and who counted -- but not the
figure, which is theirs to state, not to copy.

Confirming changes only the count row. The variance journal was booked
when the count was recorded and is not touched.
"""

import os
from datetime import datetime, timezone

import object_access
import object_money
import object_records

ACTOR = "action_confirm_count"

NOT_YOURS = "No count is waiting for your confirmation under that id."


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _signed_in_self(request):
    """(user_id, None) for a person signed in as themselves, else (None, refusal)."""
    identity = request.get("_identity") or {}
    user_id = str(identity.get("user_id") or "").strip()
    if not user_id:
        return None, {"status": 403,
                      "error": "Sign in as yourself to confirm a count you witnessed."}
    if identity.get("auth_method") == "admin_token":
        return None, {"status": 403,
                      "error": ("A count is confirmed by the named witness from their "
                                "own sign-in. The admin token is nobody's sign-in.")}
    return user_id, None


def GET(request):
    user_id, refused = _signed_in_self(request)
    if refused:
        return refused
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    # access: only rows naming the caller as their pending witness are kept, keyed by identity
    pending = [r for r in access.fenced("value_account_counts", object_records.read_collection_records(
                   "value_account_counts", base_dir=base))
               if r.get("witnessed_by") == user_id and r.get("witness_status") == "named"]
    names = {}
    if pending:
        wanted = {r.get("value_account_id") for r in pending}
        # access: the names of only the accounts the caller was named to witness a count of
        for account in access.fenced("value_accounts", object_records.read_collection_records(
                "value_accounts", base_dir=base)):
            if account.get("id") in wanted:
                names[account["id"]] = account.get("name") or account["id"]
    return {
        "status": 200,
        "counts": [{"count_id": r.get("id"),
                    "value_account_id": r.get("value_account_id"),
                    "account_name": names.get(r.get("value_account_id"), ""),
                    "counted_on": r.get("counted_on"),
                    "counted_by": r.get("counted_by"),
                    "recorded_at": r.get("created_at", "")}
                   for r in pending],
        "how": ("POST count_id and counted_minor, the figure you counted, to confirm. "
                "A different figure is recorded as your refusal to confirm."),
    }


def POST(request):
    user_id, refused = _signed_in_self(request)
    if refused:
        return refused
    count_id = str(request.get("count_id") or "").strip()
    if not count_id:
        return {"status": 400, "error": "count_id is required."}
    try:
        stated = int(request.get("counted_minor"))
    except (TypeError, ValueError):
        return {"status": 400,
                "error": ("State the figure you counted as counted_minor, a whole "
                          "number of the denomination's smallest unit.")}

    base = _base_dir()
    try:
        # access: answered only to the user the row names as its witness, checked below
        row = object_records.get_collection_record("value_account_counts", count_id,
                                                   base_dir=base)
    except (LookupError, ValueError):
        row = None
    if row is not None and row.get("counted_by") == user_id:
        return {"status": 403,
                "error": ("You recorded this count. It is confirmed by the witness you "
                          "named, from their own sign-in, not by the person counting.")}
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if row is None or not row.get("witnessed_by") or row.get("witnessed_by") != user_id:
        return {"status": 404, "error": NOT_YOURS}
    # Being the named witness is stricter than the allow rules, not than a require.
    if not access.within_requires("update", "value_account_counts", row):
        return {"status": 404, "error": NOT_YOURS}
    status = row.get("witness_status") or ""
    if not status and str(row.get("witnessed_by") or "").strip():
        # ONLY a count recorded before witnesses were checked
        # (value_account_counts v4: a typed witnessed_by and no
        # witness_status, what record_count.witness_status reads as
        # "unchecked"): its witnessed_by was typed, not resolved, so a user
        # whose id happens to match it is not the person it named. Kept as
        # stored and read as unchecked; it stays self-certified. Every other
        # row keeps the answer it always had, word for word, below.
        return {"status": 409, "witness_status": "unchecked",
                "error": ("This count was recorded before witnesses were checked: its witness "
                          "name was typed, not chosen from the users, so it cannot be "
                          "confirmed. It stays self-certified; count again with a witness.")}
    if status != "named":
        return {"status": 409,
                "error": f"You have already answered for this count ({status or 'not named'})."}

    try:
        recorded = int(row.get("counted_minor"))
    except (TypeError, ValueError):
        recorded = None
    agrees = recorded is not None and stated == recorded
    answer = "confirmed" if agrees else "disputed"
    try:
        # access: system write, the caller is the row's named witness (checked above)
        object_records.update_collection_record(
            "value_account_counts", count_id,
            {"witness_status": answer, "witness_stated_minor": str(stated),
             "witness_answered_at": datetime.now(timezone.utc).isoformat()},
            base_dir=base, actor=f"{ACTOR}:{user_id}", preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(row),
            row_check=access.row_check("update", "value_account_counts"))
    except object_records.VersionConflictError:
        return {"status": 409,
                "error": "This count changed while you were answering. Look again and retry."}

    if not agrees:
        return {"status": 409, "count_id": count_id, "witness_status": "disputed",
                "assurance": object_money.assurance_for("physical_count"),
                "error": ("The figure you stated does not match the recorded count, so "
                          "you have NOT confirmed it. Your figure is recorded on the count "
                          "as a refusal to confirm; the account owner sees it. Count again "
                          "together to settle it.")}
    return {"status": 200, "count_id": count_id, "witness_status": "confirmed",
            "assurance": object_money.assurance_for("physical_count", witnessed=True)}
