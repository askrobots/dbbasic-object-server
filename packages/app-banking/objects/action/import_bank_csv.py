"""action_import_bank_csv -- read a bank's CSV export through a saved profile.

POST {bank_account_id, profile_id, content, opening_balance_cents?,
closing_balance_cents?, period_start?, period_end?}

The evidence-handling posture (plan/bank-import-reconciliation-spec.md):

1. **File-level idempotency** -- the same file re-imported is a no-op,
   reported as already_imported with the original import's id. Operators
   re-upload by accident constantly; that must be boring, not destructive.
   An import that stopped part-way (a crash after the import row, before
   its last line) is RESUMED by re-importing the file: the missing lines
   land under the original import, nothing is doubled
   (object_banking.land_import; until 2026-11-28 the half-loaded file was
   "already imported" forever).
2. **Deterministic parsing** -- the profile's column_map decides how to
   read the file. AI helps AUTHOR a profile once; it never re-reads
   statements, because a fraud control cannot be nondeterministic.
3. **The statement checks itself** -- tie-out (opening + lines == closing)
   and continuity (this opening == the previous statement's closing) run
   here, and their verdict SETS the import's status. Flagged imports still
   store their lines: evidence is evidence, and hiding a truncated
   statement is exactly the failure this control exists to catch.
4. **Line-level dedup** -- lines already on file for this account (by the
   bank's transaction id, else a content hash) are skipped and counted,
   so overlapping date ranges between statements are safe. This action
   writes at the storage level (never through the HTTP hook), so it
   performs the same check hook_bank_lines enforces for direct writers.

Nothing here posts to the books. Imported lines are the OTHER party's
record; journals only ever come from resolving a line deliberately.
"""

import json
import os

import object_access
import object_banking
import object_records

ACTOR = "action_import_bank_csv"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def POST(request):
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id") or ""
    if not user_id:
        return {"status": 403, "error": "Sign in to import a statement."}

    bank_account_id = str(request.get("bank_account_id") or "").strip()
    profile_id = str(request.get("profile_id") or "").strip()
    content = request.get("content")
    if not bank_account_id or not isinstance(content, str) or not content.strip():
        return {"status": 400, "error": "bank_account_id and content are required."}

    base = _base_dir()
    # The account is the unit of access: asked of the permission engine (the
    # same answer the value_accounts API gives), not "has an owner who is not
    # me", which let anybody act on an account that had no owner. A refused
    # account reads exactly like a missing one.
    access = object_access.Access(identity, base_dir=base)
    account = access.get("value_accounts", bank_account_id, action=object_access.UPDATE)
    if account is None:
        return {"status": 404, "error": f"Bank account not found: {bank_account_id}"}

    column_map = {}
    profile = None
    if profile_id:
        # A profile is its owner's: reading another person's column map by id
        # is refused like a missing one.
        profile = access.get("bank_import_profiles", profile_id)
        if profile is None:
            return {"status": 404, "error": f"Import profile not found: {profile_id}"}
        try:
            column_map = json.loads(profile.get("column_map") or "{}")
        except (ValueError, TypeError):
            return {"status": 409,
                    "error": f"Profile {profile_id} has an unparseable column_map."}
    if not column_map:
        column_map = request.get("column_map") or {}
    if not isinstance(column_map, dict) or not column_map:
        return {"status": 400,
                "error": "No column_map: pass profile_id (preferred) or an inline column_map."}

    digest = object_banking.file_hash(content)
    try:
        prior = object_banking.find_import_by_file_hash(
            bank_account_id, digest, base_dir=base, strict=True)
    except Exception as exc:
        return {"status": 409,
                "error": ("Could not read this account's existing statements "
                          f"and lines ({str(exc)[:160]}), so nothing was "
                          "imported: an unreadable history would let the "
                          "same lines go on file twice.")}

    try:
        parsed = object_banking.parse_statement_csv(content, column_map)
    except object_banking.ImportError_ as exc:
        return {"status": 422, "error": f"Could not read the statement: {exc}"}
    if not parsed:
        return {"status": 422, "error": "The statement had no data rows."}
    lines = object_banking.assign_line_hashes(parsed)

    try:
        known = object_banking.existing_line_keys(
            bank_account_id, base_dir=base, strict=True)
    except Exception as exc:
        return {"status": 409,
                "error": ("Could not read this account's existing statements "
                          f"and lines ({str(exc)[:160]}), so nothing was "
                          "imported: an unreadable history would let the "
                          "same lines go on file twice.")}

    if prior is not None:
        # Already imported -- but a crash may have stopped it part-way, so
        # land whatever of this file is not on file yet, under the import
        # it belongs to. A complete import lands nothing: a no-op.
        landed = object_banking.land_lines(
            prior.get("id"), bank_account_id, lines, account=account,
            user_id=user_id, base_dir=base, actor=ACTOR, known=known)
        if landed["imported"]:
            return {"status": 200, "already_imported": True, "resumed": True,
                    "import_id": prior.get("id"), "imported": landed["imported"],
                    "duplicates": landed["duplicates"],
                    "note": (f"This file's import had stopped part-way; the "
                             f"{landed['imported']} missing line(s) were added "
                             "to it. Its checks are the ones recorded when it "
                             "was first imported.")}
        return {"status": 200, "already_imported": True, "import_id": prior.get("id"),
                "imported": 0, "duplicates": 0,
                "note": "This exact file was already imported; nothing changed."}

    dates = sorted(l["posted_on"] for l in lines if l.get("posted_on"))
    period_start = str(request.get("period_start") or "").strip() or (dates[0] if dates else "")
    period_end = str(request.get("period_end") or "").strip() or (dates[-1] if dates else "")

    try:
        gates = object_banking.run_gates(
            lines, bank_account_id=bank_account_id,
            opening_balance_cents=request.get("opening_balance_cents"),
            closing_balance_cents=request.get("closing_balance_cents"),
            period_start=period_start, base_dir=base, strict=True)
    except Exception as exc:
        return {"status": 409,
                "error": ("Could not read this account's existing statements "
                          f"and lines ({str(exc)[:160]}), so nothing was "
                          "imported: an unreadable history would let the "
                          "same lines go on file twice.")}

    # Deterministic, so two overlapping first imports of one file converge
    # on one import row (object_banking.land_import).
    import_id = object_banking.import_id_for(bank_account_id, digest)
    import_row = {
        "id": import_id,
        "bank_account_id": bank_account_id,
        "profile_id": profile_id,
        "source_format": (profile or {}).get("source_format", "csv") or "csv",
        "file_hash": digest,
        "period_start": period_start,
        "period_end": period_end,
        # is_present, not `or ""`: a zero balance is a real balance.
        "opening_balance_cents": (str(request.get("opening_balance_cents")).strip()
                                  if object_banking.is_present(request.get("opening_balance_cents")) else ""),
        "closing_balance_cents": (str(request.get("closing_balance_cents")).strip()
                                  if object_banking.is_present(request.get("closing_balance_cents")) else ""),
        "line_count": str(len(lines)),
        "status": gates["status"],
        "flags": object_banking.flags_json(gates),
        "owner_id": user_id,
    }
    if account.get("entity_id"):
        import_row["entity_id"] = account["entity_id"]
    # The row, then the lines (bank_lines.import_id is a relation to it). A
    # failure after the row raises; re-importing the file resumes it (above).
    landed = object_banking.land_import(
        import_row, lines, account=account, user_id=user_id, base_dir=base,
        actor=ACTOR, known=known)
    if landed is None:
        return {"status": 200, "already_imported": True, "import_id": import_id,
                "imported": 0, "duplicates": 0,
                "note": ("This exact file is being imported by another request "
                         "right now; nothing more changed here.")}
    imported, duplicates = landed["imported"], landed["duplicates"]

    return {
        "status": 200,
        "import_id": import_id,
        "imported": imported,
        "duplicates": duplicates,
        "import_status": gates["status"],
        "failed_checks": gates["failed"],
        "checks": gates["checks"],
        "period": {"start": period_start, "end": period_end},
    }
