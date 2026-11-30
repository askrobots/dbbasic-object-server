"""Pre-write hook for bank_lines: what a schema cannot say.

Two jobs remain, both small.

**On CREATE, stamp the line hash.** A CSV export rarely carries the bank's
own transaction id, so the fallback key is a content hash of date, amount
and description (plan/bank-import-reconciliation-spec.md section 2). The
schema declares `line_hash` unique per bank account, but a unique key
compares a stored value, and a line POSTed without one has none: this hook
computes it so that the key has something to hold. Nobody can write a
formula that is a sha256, so this stays code.

**On UPDATE, a line marked `matched` must say what it matched.** A status
with no substance is a claim without evidence. The schema cannot express
"required when match_status is matched".

Everything else this hook used to do is declared:

- *A statement line lands exactly once per bank account* -- the schema's two
  `unique` keys (`external_id`, `line_hash`, each scoped to the bank
  account), checked inside the write lock for every writer. The hook's own
  read ran before the lock, so two overlapping posts of one line both
  landed.
- *The bank's words are immutable* -- `locked_when` freezes every field
  except the reconciliation work (`match_status`, `matched_to`,
  `resolved_as`, `suggestions`, `owner_id`, `entity_id`), for every writer
  and not only the public one. A correction comes from re-importing a
  corrected statement, never from reshaping the evidence to agree with the
  books. Deleting stays a permissions matter (`allow_delete`; the owner
  fallback is denied in the rules).
- *matched_to is `collection/id`* -- `validation.pattern` on the field.
"""

import object_banking


def BEFORE_WRITE(request):
    action = request.get("action")
    if action == "update":
        existing = request.get("existing") or {}
        changes = request.get("changes") or {}
        if changes.get("match_status") == "matched":
            target = str(changes.get("matched_to") or existing.get("matched_to") or "").strip()
            if not target:
                return {"error": "Set matched_to (e.g. payments/<id>) when marking a line matched.",
                        "status": 400}
        return None
    if action != "create":
        return None
    record = request.get("record") or {}

    if str(record.get("line_hash") or "").strip():
        return None
    if not str(record.get("bank_account_id") or "").strip():
        return None  # required-field validation owns this
    try:
        amount = int(record.get("amount_cents") or 0)
    except (TypeError, ValueError):
        return None  # schema validation reports the type error properly
    stamped = dict(record)
    stamped["line_hash"] = object_banking.line_hash(
        str(record.get("posted_on") or ""), amount, str(record.get("description") or ""))
    return {"record": stamped}
