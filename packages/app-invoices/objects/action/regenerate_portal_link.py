"""action_regenerate_portal_link -- mint a fresh customer-payment-portal
capability token for an invoice, invalidating whatever token was live
before (plan/customer-payment-portal-spec.md).

This is the ONLY place a client can cause invoices.portal_token to be
set. portal_token is schema read_only (never client-submitted directly,
same posture invoice_totals.py's docstring documents for stamped totals);
this object writes it with object_records.update_collection_record's
preserve_read_only=True, the "trusted, explicit, opt-in... never wired to
an HTTP request payload" escape hatch object_records.py itself reserves
for exactly this: a caller that owns the field's derivation, not a
pass-through of client input. The client controls WHETHER a new token is
minted (by calling this action at all); it never controls WHAT the token
is.

Doubles, today, as the only way a portal_token is minted for an invoice
the owner has not yet had dunned (system_invoice_aging mints one lazily
the first time a dunning email needs a working link, but that only fires
once an invoice is overdue). Wiring eager token issuance into the invoice
"send" flow itself (draft -> sent) is a natural next step, but that logic
lives in objects this task's edit boundary does not include (site_invoices
/ any hook on the invoices collection) -- flagged for whoever owns that
surface next, not solved here by reaching outside the boundary.

Regeneration is the correct response to a leaked link (a customer forwards
the email, a token ends up in a log, etc): the OLD token stops matching
anything the instant this writes, because site_invoice_portal's lookup is
a live scan against the current stored value, not a cached credential.
"""
from __future__ import annotations

import os
import secrets

import object_access
import object_corrections
import object_records

ACTOR = "action_regenerate_portal_link"
DATA_DIR_ENV = "DBBASIC_DATA_DIR"


def _base_dir() -> str:
    return os.environ.get(DATA_DIR_ENV, "data")


def POST(request):
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id") or ""
    is_admin = "admin" in (identity.get("roles") or [])
    if not user_id:
        return {"status": 403, "error": "Sign in to regenerate a portal link."}

    invoice_id = str(request.get("invoice_id") or "").strip()
    if not invoice_id:
        return {"status": 400, "error": "invoice_id is required"}

    base = _base_dir()
    try:
        # access: owner-or-admin check on the invoice, on the next lines
        invoice = access.fenced_row("invoices", object_records.get_collection_record("invoices", invoice_id, base_dir=base))
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return {"status": 404, "error": f"Invoice not found: {invoice_id}"}

    # Owner-or-admin, same shape as app-finance's reverse_journal and
    # app-banking's resolve_bank_line: the object enforces this itself
    # (execute is granted broadly to "registered"; ownership is not a
    # row_filter concern for an action, it is this check).
    # The staff member who raised a machine-raised invoice (raised_by,
    # read only, app-invoices 0.25.0) may too: the invoice is the
    # customer's since the owner's decision B3a, and the manager who sent
    # it is the one who answers "the link does not work". Only while they
    # still hold a staff ROLE that may update invoices (app-invoices
    # 0.26.0, the B3 security review): raised_by is a record of who raised
    # the bill, not a grant that outlives the job -- a manager who has
    # since lost the role (left, moved to the till) no longer kills the
    # customer's link. Asked of the role rules alone
    # (object_corrections.role_grants), so owning some other invoice or a
    # registered grant does not count.
    raiser = (str(invoice.get("raised_by") or "") == user_id
              and object_corrections.role_grants(access, "update", collection="invoices",
                                                 record=invoice))
    # Owning the invoice narrows the permission engine, never replaces it:
    # the owner's path needs the engine's update too (legacy's owner
    # fallback or a rule; under dron-1 only a rule).
    owner = invoice.get("owner_id") == user_id and access.can("update", "invoices", invoice)
    if not is_admin and not owner and not raiser:
        return {
            "status": 403,
            "error": ("Only the invoice's owner, the staff member who raised it while they "
                      "still hold a role that may update invoices, or an admin may "
                      "regenerate its portal link."),
        }

    token = secrets.token_urlsafe(32)
    # access: owner-or-admin check on the invoice, on the next lines
    object_records.update_collection_record(
        "invoices",
        invoice_id,
        {"portal_token": token},
        base_dir=base,
        actor=ACTOR,
        preserve_read_only=True,
     row_check=access.row_check("update", "invoices"))
    return {"status": 200, "ok": True, "invoice_id": invoice_id, "path": f"/pay/{token}"}
