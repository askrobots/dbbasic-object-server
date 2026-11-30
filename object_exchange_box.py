"""object_exchange_box -- one box's side of the exchange: who it is, who its
partners are, what arrived and what it sends.

object_exchange holds the primitives (canonical bytes, keys, signatures,
the transport). This module reads and writes the app-exchange collections
and is what the package's objects call: the profile at
`/.well-known/dbbasic`, the inbound endpoint (`POST /webhooks/exchange`,
the core raw-body route, so the bytes we keep are the bytes that arrived),
the operator's actions and the daemon's delivery pass. It lives at the
root rather than inside the package because four objects share it and
package objects cannot import one another; it imports no optional
dependency itself (everything signed goes through object_exchange).

## Who is trusted, and for what

- **A partner is explicit and mutual** (trading_partners). Box A asks
  (`connect`): it fetches B's profile from B's own domain, pins the keys it
  lists, and sends B a signed `connection_request` carrying A's profile.
  B stores the request as `pending` and does nothing else: it makes no
  outbound request on behalf of a stranger (an unknown sender must not be
  able to make our box fetch URLs). B's operator `accept`s: only then does
  B fetch A's profile from A's domain, check that the key the request was
  signed with is the one A's domain publishes, pin A's keys and answer with
  a signed `connection_accept`, which A verifies against the keys it pinned
  when it asked. Either side `disconnect`s; the next delivery is refused,
  because every inbound check re-reads the partner row.
- **Pinned keys, not the profile, decide.** A document verifies only against
  keys pinned for that partner. A partner who rotates sends, with each
  delivery, the vouches its keys carry (the old key signing the new one); a
  new key is pinned only when a key we already pinned vouched for it. A key
  nobody vouched for is refused, and the partner must reconnect.
- **The partner principal.** Turning a document into records (`_map_*`)
  runs as a synthetic subject, `exchange-partner:<domain>` with the single
  role `exchange_partner`, asked through object_access like any other
  writer. app-exchange's rules grant that role create on exactly the
  collections a document becomes (orders and order_lines, supplier_bills
  and supplier_bill_lines) and nothing else, so what a partner can cause on
  our box is declared in a rules file a reviewer can read, not decided here.

## The inbound checks, in order

Size, shape, the sender is a connected partner (one answer for unknown and
disconnected, so the endpoint does not tell a prober who our partners
are), both signatures are by keys pinned for it (the document's and the
delivery's), the delivery names this envelope and its stamp is inside the
clock window, the recipient is us, the document is well formed, its type
is one this partner may send us, and its (sender, id) is new. Only then is
it written -- verbatim, frozen by `locked_when`, with `unique` on (sender,
id) deciding a race inside the write lock -- and a receipt signed. A
duplicate (sender, id) with the same envelope stores nothing and gets back
the receipt the first one got; the same id with a different envelope is a
409, because answering it with the first document's receipt would tell the
sender we stored something we did not.

## Reactions after the write

Mapping into business records happens after the inbox row exists, in the
same request: this is a storage-level writer, so it performs its own
reaction (docs/logic-decisions.md #9) rather than relying on a change
dispatcher that is off on a stock install. It never changes the receipt:
the receipt means "stored and verified", not "accepted by the business".
A document that cannot be mapped stays in the inbox with the reason and
`mapping_status = needs_attention`, which the package declares as an
attention queue. An invoice becomes a supplier bill in `received`; nothing
here, or anywhere in the exchange, pays one.

## Delivery

Sending writes a signed envelope into exchange_outbox and returns; the
daemon's pass (`deliver_due`, scheduled by app-exchange) posts each due row
with a freshly signed delivery stamp, verifies the receipt that comes back
against the partner's pinned keys, and retries with exponential backoff on
no answer or a 5xx. Retrying is safe because delivery is idempotent at the
receiver (unique (sender, id)), and costs nothing: this is not a paid call.
Two passes overlapping can deliver the same row twice; the receiver stores
it once and returns one receipt, so no claim is taken.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

import object_access
import object_collections
import object_exchange as ex
import object_ids
import object_lines
import object_records
import object_schemas

ACTOR = "exchange"
PARTNER_ROLE = "exchange_partner"
# Besides the policy's admin roles (admin, superuser by default), the role
# that may manage partners and keys: the business's owner.
MANAGER_ROLE = "owner"
IDENTITY_ID = "self"

# A box holds at most this many unanswered connection requests. Strangers
# can make them (that is what a request is), so they are bounded.
MAX_PENDING_REQUESTS = 100

RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 6 * 3600
MAX_ATTEMPTS = 12

MAPPED = "mapped"
NEEDS_ATTENTION = "needs_attention"
AWAITING_CONFIRMATION = "awaiting_confirmation"


class Refusal(Exception):
    """An answer that is not a success: an HTTP status, a stable code and a
    sentence for a person."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def answer(self) -> dict[str, Any]:
        return {"status": self.status, "ok": False, "code": self.code,
                "error": self.message, **self.extra}


def base_dir() -> str:
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _rows(collection: str, base: str) -> list[dict[str, Any]]:
    """Every row; [] when the collection is not installed (a fact: nothing
    is there). Any other failure propagates: unreadable is not empty."""
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _installed(collection: str, base: str) -> bool:
    """A package declared it. Not "the name is known": a permission rule
    naming a collection makes the name known (app-exchange's own rules name
    supplier_bills), and writing to a collection nobody declared would make
    rows no schema validates."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base)
    except (object_schemas.SchemaNotFoundError, object_collections.CollectionNotFoundError):
        return False
    return schema.get("source") != "derived" and bool(schema.get("fields"))


def _get(collection: str, record_id: str, base: str) -> dict[str, Any] | None:
    try:
        return object_records.get_collection_record(collection, record_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError,
            object_collections.CollectionNotFoundError):
        return None


def _json(text: Any, default: Any) -> Any:
    try:
        return json.loads(text) if _text(text) else default
    except ValueError:
        return default


def _types(text: Any) -> list[str]:
    return [t for t in (part.strip() for part in _text(text).split(",")) if t]


def is_manager(access: object_access.Access) -> bool:
    return access.is_admin or MANAGER_ROLE in access.subject.roles


STAFF_ROLE = "manager"


def is_staff(access: object_access.Access) -> bool:
    """Admins, the owner role, and role:manager, the platform's staff role
    (the one app-invoices and app-payments give invoice money, order status
    and payments to). A plain registered user is a customer: checkout and the
    subscription biller raise orders and invoices OWNED BY the customer, so
    "may update this record" alone would let a customer send their own
    invoice to a partner box in the business's name."""
    return is_manager(access) or STAFF_ROLE in access.subject.roles


def require_manager(identity: Mapping[str, Any] | None, base: str) -> object_access.Access:
    access = object_access.Access(identity, base_dir=base)
    if not is_manager(access):
        raise Refusal(403, "not_allowed",
                      "Only an admin or the owner manages trading partners and keys.")
    return access


# --- identity and keys -------------------------------------------------------------

def identity(base: str) -> dict[str, Any] | None:
    return _get("exchange_identity", IDENTITY_ID, base)


def require_identity(base: str) -> dict[str, Any]:
    row = identity(base)
    if not row or not _text(row.get("domain")):
        raise Refusal(409, "not_configured",
                      "This box has no exchange identity yet: an admin sets its domain "
                      "and company name (action_exchange_admin, op=setup).")
    return row


def keys(base: str) -> list[dict[str, Any]]:
    rows = _rows("exchange_keys", base)
    return sorted(rows, key=lambda r: _text(r.get("created_at")))


def active_key(base: str) -> dict[str, Any]:
    active = [r for r in keys(base) if _text(r.get("status")) == "active"]
    if not active:
        raise Refusal(409, "no_key", "This box has no active exchange key; run setup.")
    row = active[-1]
    if not ex.has_private_key(base, _text(row.get("key_id"))):
        raise Refusal(409, "private_key_missing",
                      f"The private key for {row.get('key_id')} is not on this box (a restore "
                      f"does not bring it back: backups never hold it). Put the key file back "
                      f"under the data directory's exchange/private/, or rotate the key and "
                      f"have partners reconnect.")
    return row


def _sign(base: str, message: bytes) -> dict[str, str]:
    return ex.sign(base, _text(active_key(base).get("key_id")), message)


def _vouches(base: str) -> list[dict[str, Any]]:
    """Every vouch our keys carry, so a partner can follow a chain of
    rotations from a key it pinned to the one signing now."""
    out = []
    for row in keys(base):
        signature = _json(row.get("vouch_signature"), None)
        if signature:
            out.append({"key_id": row["key_id"], "public_key": row["public_key"],
                        "vouched_by": row.get("vouched_by"), "signature": signature})
    return out


def _new_key_row(base: str, *, vouched_by: str = "") -> dict[str, Any]:
    key_id, public = ex.generate_key(base)
    row = {"id": key_id[8:], "key_id": key_id, "public_key": public, "status": "active",
           "created_at": ex.utc_stamp(), "retired_at": "", "vouched_by": "",
           "vouch_signature": ""}
    if vouched_by:
        row["vouched_by"] = vouched_by
        row["vouch_signature"] = json.dumps(
            ex.sign(base, vouched_by, ex.vouch_message(key_id, public)))
    object_records.create_collection_record("exchange_keys", row, base_dir=base, actor=ACTOR,
                                            preserve_read_only=True)
    return row


def setup(base: str, *, domain: str, company_name: str,
          document_types: list[str] | None = None) -> dict[str, Any]:
    """Name this box (its domain and company) and make its first key."""
    ex._ed25519()  # refuse before writing anything when the extra is missing
    domain = _text(domain).lower()
    if not ex.valid_domain(domain):
        raise Refusal(400, "bad_domain", "The domain must be a DNS name like supplier.example.")
    if not _text(company_name):
        raise Refusal(400, "bad_name", "The company name is required.")
    types = document_types or list(ex.DOCUMENT_TYPES)
    unknown = [t for t in types if t not in ex.DOCUMENT_TYPES]
    if unknown:
        raise Refusal(400, "bad_types", f"Unknown document types: {', '.join(unknown)}")
    current = identity(base)
    fields = {"domain": domain, "company_name": _text(company_name),
              "document_types": ",".join(types), "updated_at": ex.utc_stamp()}
    if current:
        if _text(current.get("domain")) and _text(current["domain"]) != domain:
            raise Refusal(409, "domain_fixed",
                          "This box's exchange domain is already set; partners pinned it. "
                          "A new domain is a new identity, not an edit.")
        fields["profile_version"] = str(int(_text(current.get("profile_version")) or "1") + 1)
        object_records.update_collection_record("exchange_identity", IDENTITY_ID, fields,
                                                base_dir=base, actor=ACTOR)
    else:
        object_records.create_collection_record(
            "exchange_identity", {"id": IDENTITY_ID, "profile_version": "1", **fields},
            base_dir=base, actor=ACTOR)
    if not [r for r in keys(base) if _text(r.get("status")) == "active"]:
        _new_key_row(base)
    return profile(base)


def rotate_key(base: str) -> dict[str, Any]:
    """A new active key, vouched for by the old one; the old key is listed as
    retired (so what it signed still verifies) and its private half removed."""
    require_identity(base)
    old = active_key(base)
    new = _new_key_row(base, vouched_by=_text(old["key_id"]))
    object_records.update_collection_record(
        "exchange_keys", old["id"], {"status": "retired", "retired_at": ex.utc_stamp()},
        base_dir=base, actor=ACTOR)
    ex.destroy_private_key(base, _text(old["key_id"]))
    row = identity(base) or {}
    object_records.update_collection_record(
        "exchange_identity", IDENTITY_ID,
        {"profile_version": str(int(_text(row.get("profile_version")) or "1") + 1),
         "updated_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)
    return {"ok": True, "retired": old["key_id"], "active": new["key_id"]}


def profile(base: str) -> dict[str, Any]:
    """The public profile, signed by the active key."""
    row = require_identity(base)
    domain = _text(row["domain"])
    body = {
        "dbbasic_profile": ex.PROFILE_VERSION,
        "profile_version": int(_text(row.get("profile_version")) or "1"),
        "domain": domain,
        "company_name": _text(row.get("company_name")),
        "exchange_endpoint": ex.endpoint_for(domain),
        "dron_document": ex.DRON_DOCUMENT_VERSION,
        "document_types": _types(row.get("document_types")),
        "keys": [{"key_id": k["key_id"], "alg": ex.ALG, "public_key": k["public_key"],
                  "status": k["status"], "created_at": k.get("created_at") or "",
                  "retired_at": k.get("retired_at") or ""}
                 for k in keys(base)],
        "key_vouches": _vouches(base),
    }
    body["signature"] = _sign(base, ex.profile_message(body))
    return body


def check_profile(fetched: Any, domain: str) -> dict[str, Any]:
    """A partner's profile as fetched from its own domain: it names that
    domain, its endpoint is on it, and it is signed by an active key it
    lists. Returns it, or raises Refusal."""
    if not isinstance(fetched, Mapping) or fetched.get("dbbasic_profile") != ex.PROFILE_VERSION:
        raise Refusal(502, "bad_profile", f"{domain} did not answer with a dbbasic profile.")
    if fetched.get("domain") != domain:
        raise Refusal(502, "bad_profile", f"The profile at {domain} names another domain.")
    if not ex.endpoint_on_domain(fetched.get("exchange_endpoint"), domain):
        raise Refusal(502, "bad_profile",
                      f"The profile at {domain} sends documents off its own domain.")
    listed = {k.get("key_id"): k for k in fetched.get("keys") or [] if isinstance(k, Mapping)}
    signature = fetched.get("signature") or {}
    signer = listed.get(signature.get("key_id") if isinstance(signature, Mapping) else None)
    if not signer or signer.get("status") != "active" or not ex.verify(
            signer.get("public_key"), ex.profile_message(fetched), signature):
        raise Refusal(502, "bad_profile", f"The profile at {domain} is not signed by its own key.")
    return dict(fetched)


def _profile_keys(fetched: Mapping[str, Any]) -> list[dict[str, str]]:
    return [{"key_id": k["key_id"], "public_key": k["public_key"]}
            for k in fetched.get("keys") or []
            if isinstance(k, Mapping) and k.get("key_id") == ex.key_id_for(
                ex.unb64u(k.get("public_key") or ""))]


def fetch_profile(domain: str) -> dict[str, Any]:
    try:
        status, payload = ex.request_json("GET", ex.profile_url(domain))
    except ex.TransportError as exc:
        raise Refusal(502, "unreachable", f"{domain} could not be reached: {exc}") from exc
    if status != 200:
        raise Refusal(502, "bad_profile", f"{domain} answered {status} for its profile.")
    return check_profile(payload, domain)


def record_key_backup(base: str, where: str) -> dict[str, Any]:
    """The operator says where the active private key is backed up. The box
    cannot see a backup (the key is deliberately in none of its own), so
    this is a person's statement, recorded with when they made it, and
    what the readiness check reports; it is asked again after a rotation,
    because the new key is a new file."""
    where = _text(where)[:300]
    if not where:
        raise Refusal(400, "no_location",
                      "Say where the key is kept (\"1Password, vault Ops\", \"sealed USB in the safe\").")
    key = active_key(base)
    object_records.update_collection_record(
        "exchange_keys", key["id"], {"backup_note": where, "backed_up_at": ex.utc_stamp()},
        base_dir=base, actor=ACTOR)
    return {"ok": True, "key_id": key["key_id"], "backup_note": where}


def _check(checks: list[dict[str, Any]], check_id: str, severity: str, finding: str,
           fix: str = "") -> None:
    checks.append({"id": check_id, "ok": severity == "ok", "severity": severity,
                   "finding": finding, "fix": fix})


def readiness(base: str) -> dict[str, Any]:
    """Everything a box needs to trade, checked and said in plain words, each
    with the fix. The two-company simulation needed someone who knew the
    internals: totals stamped by hand on a stock box, the manager role to
    issue invoices, the private key backed up by hand, the daemon running
    for anything to be delivered. Read-only: it changes nothing."""
    import object_daemon_status
    import object_identity

    checks: list[dict[str, Any]] = []
    if ex.available():
        _check(checks, "crypto", "ok", "The signing library (the exchange extra) is installed.")
    else:
        _check(checks, "crypto", "error", "The signing library is not installed, so nothing can be "
               "signed, sent or received.", ex.EXTRA_HINT)

    me = identity(base)
    domain = _text((me or {}).get("domain"))
    if domain:
        _check(checks, "domain", "ok", f"This box trades as {domain} "
               f"({_text(me.get('company_name'))}). Partners reach it at "
               f"{ex.endpoint_for(domain)}; that address must serve this box over HTTPS.")
    else:
        _check(checks, "domain", "error", "This box has no trading name yet.",
               "As an admin or owner: action_exchange_admin {\"op\": \"setup\", \"domain\": "
               "\"yourcompany.example\", \"company_name\": \"Your Company Ltd\"}. The domain is "
               "permanent: it is who you are to every partner.")

    active = [k for k in keys(base) if _text(k.get("status")) == "active"]
    if domain and not active:
        _check(checks, "key", "error", "There is no signing key.", "Run setup again to make one.")
    elif active:
        key = active[-1]
        path = ex.private_dir(base) / f"{_text(key['key_id'])[8:]}.key"
        if not ex.has_private_key(base, _text(key["key_id"])):
            _check(checks, "key", "error",
                   f"The private key {key['key_id']} is missing from {path}, so nothing can be "
                   f"signed (a restore does not bring it back: no backup holds it).",
                   "Put the key file back from where you keep it, or rotate the key "
                   "(op=rotate_key) and ask partners to reconnect.")
        elif _text(key.get("backup_note")):
            _check(checks, "key", "ok", f"The signing key is at {path}; you said it is backed up "
                   f"in: {key['backup_note']} ({key.get('backed_up_at')}).")
        else:
            _check(checks, "key", "warning",
                   f"The signing key is at {path} and nobody has said it is backed up. No backup "
                   f"this box makes contains it: lose the disk and you lose the identity every "
                   f"partner trusts.",
                   f"Copy {path} somewhere safe with your other secrets, then record where: "
                   f"action_exchange_admin {{\"op\": \"record_key_backup\", \"where\": \"...\"}}.")

    status = object_daemon_status.reactions_status(base_dir=base)
    queued = sum(1 for r in _rows("exchange_outbox", base) if _text(r.get("status")) == "queued")
    if status["daemon"]["running"]:
        _check(checks, "daemon", "ok", "The daemon is running: queued documents are delivered "
               "every three minutes.")
    else:
        _check(checks, "daemon", "error",
               "The daemon is not running, so nothing you send is delivered"
               + (f" ({queued} document(s) waiting)" if queued else "") + ".",
               "Run `python object_daemon.py` as a service beside the server (with the scheduler "
               "extra installed: pip install 'dbbasic-object-server[scheduler]'). To deliver "
               "once by hand, an admin can POST /objects/system_exchange_deliver.")
    if not status["schedules"]["croniter_available"]:
        _check(checks, "scheduler", "error", "The scheduler extra (croniter) is missing, so the "
               "delivery pass never comes due even with the daemon running.",
               "pip install 'dbbasic-object-server[scheduler]' in the server's environment.")

    handlers = status["handlers"]
    if handlers["event_handlers_enabled"] or handlers["change_dispatch_enabled"]:
        _check(checks, "totals", "ok", "The totals reactions run: an order's or invoice's total "
               "follows its lines.")
    else:
        _check(checks, "totals", "warning",
               "The totals reactions are off (the default), so editing a line does not update its "
               "order's or invoice's total. The exchange copes: a received order is totalled as it "
               "arrives, a record never totalled is totalled when you send it, and a record whose "
               "total disagrees with its lines is refused with both numbers -- but you would then "
               "have to correct it by hand.",
               "Set DBBASIC_ENABLE_CHANGE_DISPATCH=true and run the daemon (or "
               "DBBASIC_ENABLE_EVENT_HANDLERS=true for edits made through the API), so totals "
               "follow line edits.")

    try:
        users = object_identity.list_users(base_dir=base)
    except Exception:  # a status read never fails
        users = []

    def holders(role: str) -> list[str]:
        return sorted(_text(u.get("user_id")) for u in users
                      if role in (u.get("roles") or []) and _text(u.get("status") or "active") == "active")

    owners, managers = holders(MANAGER_ROLE), holders(STAFF_ROLE)
    who = (f"Owner role (manages partners and keys, sends, decides): {', '.join(owners) or 'nobody'}. "
           f"Manager role (sends documents, confirms remittances against the bank, decides on "
           f"confirmations): {', '.join(managers) or 'nobody'}. Admins can do all of it.")
    if managers:
        _check(checks, "roles", "ok", who)
    else:
        _check(checks, "roles", "warning", who + " Without a manager, recording a partner's "
               "payment (and issuing invoices at all) is left to admins.",
               "Give the people who run the books role:manager (an admin: PUT "
               "/identity/users/<user>/roles), and the business's owner role:owner.")

    partners_ = partners(base)
    by_status: dict[str, int] = {}
    for row in partners_:
        by_status[_text(row.get("status"))] = by_status.get(_text(row.get("status")), 0) + 1
    if by_status.get("pending"):
        _check(checks, "partners", "warning",
               f"{by_status['pending']} compan(y/ies) asked to connect and wait for you.",
               "Look at trading_partners rows with status pending and accept the ones you know "
               "(op=accept); ignore the rest.")
    else:
        _check(checks, "partners", "ok" if by_status.get("connected") else "warning",
               f"Connected partners: {by_status.get('connected', 0)}.",
               "" if by_status.get("connected") else
               "Connect to a partner: action_exchange_admin {\"op\": \"connect\", \"domain\": "
               "\"partner.example\"}; their owner accepts.")

    targets = {"orders": "purchase orders and confirmations (app-orders)",
               "invoices": "invoicing customers (app-invoices)",
               "payments": "recording customers' remittances (app-payments)",
               "supplier_bills": "receiving invoices and credit notes (app-bills)",
               "supplier_payments": "paying suppliers part or whole (app-bills 0.3.0)",
               "receipts": "goods receipts (app-receiving)"}
    missing = [f"{text}" for name, text in targets.items() if not _installed(name, base)]
    if missing:
        _check(checks, "packages", "warning", "Not installed, so those documents wait in the "
               "inbox: " + "; ".join(missing) + ".",
               "Install the packages for the documents you trade; waiting documents are mapped "
               "with op=remap.")
    else:
        _check(checks, "packages", "ok", "Every package a document can become is installed.")

    errors = [c for c in checks if c["severity"] == "error"]
    warnings = [c for c in checks if c["severity"] == "warning"]
    summary = ("Ready to trade." if not errors and not warnings else
               "Can trade, with things to fix." if not errors else "Not ready to trade.")
    return {"ok": True, "ready": not errors, "summary": summary,
            "errors": len(errors), "warnings": len(warnings), "checks": checks}


# --- partners ------------------------------------------------------------------------

def partners(base: str) -> list[dict[str, Any]]:
    return _rows("trading_partners", base)


def partner_by_domain(base: str, domain: str) -> dict[str, Any] | None:
    for row in partners(base):
        if _text(row.get("domain")) == domain:
            return row
    return None


def _pinned(partner: Mapping[str, Any]) -> dict[str, str]:
    return {k["key_id"]: k["public_key"] for k in _json(partner.get("pinned_keys"), [])
            if isinstance(k, Mapping) and k.get("key_id") and k.get("public_key")}


def _absorb_vouches(pinned: dict[str, str], vouches: Any) -> dict[str, str]:
    """Pinned keys plus every key a pinned key vouched for (followed until
    nothing changes, so a chain of rotations is followed)."""
    pinned = dict(pinned)
    vouches = [v for v in vouches or [] if isinstance(v, Mapping)] if isinstance(vouches, list) else []
    changed = True
    while changed:
        changed = False
        for vouch in vouches:
            key_id, public = vouch.get("key_id"), vouch.get("public_key")
            by = vouch.get("vouched_by")
            if not key_id or key_id in pinned or by not in pinned:
                continue
            try:
                derived = ex.key_id_for(ex.unb64u(public or ""))
            except ValueError:
                continue
            if derived == key_id and ex.verify(pinned[by], ex.vouch_message(key_id, public),
                                               vouch.get("signature")):
                pinned[key_id] = public
                changed = True
    return pinned


def _pin(base: str, partner: Mapping[str, Any], pinned: dict[str, str]) -> None:
    if pinned == _pinned(partner):
        return
    object_records.update_collection_record(
        "trading_partners", partner["id"],
        {"pinned_keys": json.dumps([{"key_id": k, "public_key": v}
                                    for k, v in sorted(pinned.items())])},
        base_dir=base, actor=ACTOR)


def _wire(base: str, envelope: Mapping[str, Any], signature: Mapping[str, Any]) -> dict[str, Any]:
    """What goes on the wire: the envelope and its signature, verbatim as
    stored, plus a delivery stamp signed now."""
    delivery = {"sender": envelope["sender"], "recipient": envelope["recipient"],
                "envelope_sha256": ex.sha256_hex(ex.canonical(envelope)),
                "sent_at": ex.utc_stamp()}
    return {"dron_delivery": ex.DRON_DOCUMENT_VERSION, "envelope": dict(envelope),
            "signature": dict(signature), "delivery": delivery,
            "delivery_signature": _sign(base, ex.delivery_message(delivery)),
            "key_vouches": _vouches(base)}


def _signed_envelope(base: str, **kwargs: Any) -> tuple[dict[str, Any], dict[str, str]]:
    envelope = ex.new_envelope(**kwargs)
    return envelope, _sign(base, ex.canonical(envelope))


def _post(endpoint: str, wire: Mapping[str, Any]) -> tuple[int, Any]:
    try:
        return ex.request_json("POST", endpoint, wire)
    except ex.TransportError as exc:
        raise Refusal(502, "unreachable", f"The partner could not be reached: {exc}") from exc


def connect(base: str, domain: str, *, local_owner: str) -> dict[str, Any]:
    me = require_identity(base)
    domain = _text(domain).lower()
    if not ex.valid_domain(domain):
        raise Refusal(400, "bad_domain", "The partner's domain must be a DNS name.")
    if domain == _text(me["domain"]):
        raise Refusal(400, "self", "A box cannot be its own trading partner.")
    existing = partner_by_domain(base, domain)
    if existing and _text(existing.get("status")) == "connected":
        raise Refusal(409, "already_connected", f"{domain} is already a connected partner.")
    if existing and _text(existing.get("status")) == "pending":
        raise Refusal(409, "they_asked_first",
                      f"{domain} has already asked to connect; accept their request instead.")
    fetched = fetch_profile(domain)
    fields = {
        "domain": domain, "company_name": _text(fetched.get("company_name")),
        "status": "requested", "initiated_by": "us",
        "exchange_endpoint": fetched["exchange_endpoint"],
        "pinned_keys": json.dumps(_profile_keys(fetched)),
        "profile": json.dumps(fetched, sort_keys=True),
        "receive_types": ",".join(ex.DOCUMENT_TYPES), "send_types": ",".join(ex.DOCUMENT_TYPES),
        "local_owner_id": local_owner, "requested_at": ex.utc_stamp(), "last_error": "",
    }
    if existing:
        row = object_records.update_collection_record("trading_partners", existing["id"], fields,
                                                      base_dir=base, actor=ACTOR)
    else:
        row = object_records.create_collection_record(
            "trading_partners", {"id": object_ids.new_uuid4(), **fields},
            base_dir=base, actor=ACTOR)
    envelope, signature = _signed_envelope(
        base, doc_id=f"conn-{object_ids.new_uuid4()}", doc_type="connection_request",
        sender=_text(me["domain"]), recipient=domain, body={"profile": profile(base)})
    status, answer = _post(row["exchange_endpoint"], _wire(base, envelope, signature))
    if status not in (200, 202):
        reason = answer.get("error") if isinstance(answer, Mapping) else ""
        object_records.update_collection_record(
            "trading_partners", row["id"], {"last_error": f"{status} {reason}"[:300]},
            base_dir=base, actor=ACTOR)
        raise Refusal(502, "request_refused", f"{domain} refused the request ({status}): {reason}")
    return {"ok": True, "partner_id": row["id"], "status": "requested",
            "message": f"Asked {domain} to connect; their operator must accept."}


def accept(base: str, partner_id: str, *, local_owner: str) -> dict[str, Any]:
    me = require_identity(base)
    row = _get("trading_partners", partner_id, base)
    if not row:
        raise Refusal(404, "no_partner", "No such partner.")
    if _text(row.get("status")) not in ("pending", "connected"):
        raise Refusal(409, "not_pending",
                      f"{row.get('domain')} has not asked to connect (status {row.get('status')}).")
    domain = _text(row["domain"])
    fetched = fetch_profile(domain)
    claimed = _json(row.get("profile"), {})
    request_key = _text(row.get("request_key_id"))
    published = {k["key_id"]: k["public_key"] for k in _profile_keys(fetched)}
    claimed_keys = {k["key_id"]: k["public_key"] for k in _profile_keys(claimed)}
    if not request_key or published.get(request_key) != claimed_keys.get(request_key):
        raise Refusal(409, "key_mismatch",
                      f"The request was signed with a key {domain} does not publish; "
                      f"it did not come from {domain}. Refuse it.")
    row = object_records.update_collection_record(
        "trading_partners", partner_id,
        {"status": "connected", "connected_at": ex.utc_stamp(),
         "company_name": _text(fetched.get("company_name")),
         "exchange_endpoint": fetched["exchange_endpoint"],
         "pinned_keys": json.dumps(_profile_keys(fetched)),
         "profile": json.dumps(fetched, sort_keys=True),
         "local_owner_id": _text(row.get("local_owner_id")) or local_owner,
         "disconnected_at": "", "last_error": ""},
        base_dir=base, actor=ACTOR)
    envelope, signature = _signed_envelope(
        base, doc_id=f"conn-{object_ids.new_uuid4()}", doc_type="connection_accept",
        sender=_text(me["domain"]), recipient=domain, body={"profile": profile(base)})
    status, answer = _post(row["exchange_endpoint"], _wire(base, envelope, signature))
    if status not in (200, 202):
        reason = answer.get("error") if isinstance(answer, Mapping) else ""
        raise Refusal(502, "accept_not_delivered",
                      f"Connected here, but {domain} did not take the acceptance ({status}: "
                      f"{reason}). Accept again to resend it.")
    return {"ok": True, "partner_id": partner_id, "status": "connected"}


def disconnect(base: str, partner_id: str, *, reason: str = "") -> dict[str, Any]:
    """End a relationship: refuse everything from this partner from now on,
    and tell them, with a signed connection_end, so their box shows us
    disconnected too (the simulation found the other side still showing
    "connected" and still sending). Ours is decided first and does not
    depend on theirs: if the notice cannot be delivered, we are still
    disconnected here and the answer says they were not told."""
    me = require_identity(base)
    row = _get("trading_partners", partner_id, base)
    if not row:
        raise Refusal(404, "no_partner", "No such partner.")
    was = _text(row.get("status"))
    reason = _text(reason)[:300]
    object_records.update_collection_record(
        "trading_partners", partner_id,
        {"status": "disconnected", "disconnected_at": ex.utc_stamp(), "disconnected_by": "us",
         "disconnect_reason": reason}, base_dir=base, actor=ACTOR)
    answer = {"ok": True, "partner_id": partner_id, "status": "disconnected", "notified": False,
              "message": "Documents from this partner are refused from now on."}
    if was not in ("connected", "requested") or not _text(row.get("exchange_endpoint")):
        return answer
    envelope, signature = _signed_envelope(
        base, doc_id=f"end-{object_ids.new_uuid4()}", doc_type="connection_end",
        sender=_text(me["domain"]), recipient=_text(row["domain"]),
        body={"reason": reason} if reason else {})
    try:
        status, reply = _post(_text(row["exchange_endpoint"]), _wire(base, envelope, signature))
    except Refusal as refusal:
        status, reply = 0, {"error": refusal.message}
    if 200 <= status < 300:
        answer.update(notified=True, message=answer["message"] + f" {row['domain']} was told.")
    else:
        why = reply.get("error") if isinstance(reply, Mapping) else ""
        answer["message"] += (f" {row['domain']} could not be told ({status or 'no answer'}: "
                              f"{why}); they will be refused all the same.")
    return answer


def set_types(base: str, partner_id: str, *, receive_types: Any = None,
              send_types: Any = None) -> dict[str, Any]:
    row = _get("trading_partners", partner_id, base)
    if not row:
        raise Refusal(404, "no_partner", "No such partner.")
    changes = {}
    for key, value in (("receive_types", receive_types), ("send_types", send_types)):
        if value is None:
            continue
        values = value if isinstance(value, list) else _types(value)
        unknown = [t for t in values if t not in ex.DOCUMENT_TYPES]
        if unknown:
            raise Refusal(400, "bad_types", f"Unknown document types: {', '.join(unknown)}")
        changes[key] = ",".join(values)
    if changes:
        object_records.update_collection_record("trading_partners", partner_id, changes,
                                                base_dir=base, actor=ACTOR)
    return {"ok": True, "partner_id": partner_id, **changes}


# --- inbound -----------------------------------------------------------------------------

def _refuse_not_partner() -> Refusal:
    return Refusal(403, "not_a_partner", "The sender is not a connected trading partner of this box.")


def _verify_wire(pinned: dict[str, str], wire: Mapping[str, Any],
                 envelope: Mapping[str, Any]) -> None:
    """Both signatures by pinned keys, and the delivery names this envelope."""
    signature = wire.get("signature")
    delivery = wire.get("delivery")
    delivery_signature = wire.get("delivery_signature")
    if not isinstance(signature, Mapping) or not isinstance(delivery_signature, Mapping) \
            or not isinstance(delivery, Mapping):
        raise Refusal(400, "malformed", "The delivery is missing its signatures.")
    for sig in (signature, delivery_signature):
        if sig.get("key_id") not in pinned:
            raise Refusal(403, "key_not_pinned",
                          "The document is signed with a key not pinned for this partner.")
    try:
        envelope_bytes = ex.canonical(envelope)
        delivery_bytes = ex.delivery_message(delivery)
    except ex.CanonicalError as exc:
        raise Refusal(400, "malformed", f"Not canonicalisable: {exc}") from exc
    if not ex.verify(pinned[signature["key_id"]], envelope_bytes, signature):
        raise Refusal(401, "bad_signature", "The document's signature does not verify.")
    if not ex.verify(pinned[delivery_signature["key_id"]], delivery_bytes, delivery_signature):
        raise Refusal(401, "bad_signature", "The delivery's signature does not verify.")
    if (delivery.get("envelope_sha256") != ex.sha256_hex(envelope_bytes)
            or delivery.get("sender") != envelope.get("sender")
            or delivery.get("recipient") != envelope.get("recipient")):
        raise Refusal(400, "delivery_mismatch", "The delivery does not name this document.")
    if not ex.within_window(delivery.get("sent_at")):
        raise Refusal(400, "stale_delivery",
                      "The delivery is stamped outside this box's clock window "
                      "(a replay, or a clock that is wrong).")


def inbound(base: str, raw: Any) -> dict[str, Any]:
    """Handle one POST to the exchange endpoint. Returns the answer, with
    its HTTP status in `status`."""
    try:
        return _inbound(base, raw)
    except Refusal as refusal:
        return refusal.answer()
    except ex.ExchangeUnavailable as exc:
        return {"status": 409, "ok": False, "code": "exchange_unavailable", "error": str(exc)}


def _inbound(base: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        raise Refusal(400, "malformed", "Empty body.")
    if len(raw.encode("utf-8")) > ex.MAX_DOCUMENT_BYTES:
        raise Refusal(413, "too_large", "The document is larger than this box accepts.")
    me = require_identity(base)
    ex._ed25519()
    try:
        wire = json.loads(raw)
    except ValueError as exc:
        raise Refusal(400, "malformed", "The body is not JSON.") from exc
    if not isinstance(wire, Mapping) or wire.get("dron_delivery") != ex.DRON_DOCUMENT_VERSION:
        raise Refusal(400, "malformed", "Not a dron delivery.")
    envelope = wire.get("envelope")
    if not isinstance(envelope, Mapping):
        raise Refusal(400, "malformed", "The delivery carries no envelope.")
    sender = _text(envelope.get("sender"))
    doc_type = envelope.get("type")

    if doc_type == "connection_request":
        return _inbound_connection_request(base, me, wire, envelope)

    partner = partner_by_domain(base, sender) if ex.valid_domain(sender) else None
    if doc_type in ("connection_accept", "connection_end"):
        if not partner or _text(partner.get("status")) not in ("requested", "connected"):
            # One answer for unknown and disconnected, as for every other
            # document: a notice from a partner we already let go changes
            # nothing, and saying so would tell a prober who they were.
            raise _refuse_not_partner()
    elif not partner or _text(partner.get("status")) != "connected":
        raise _refuse_not_partner()

    pinned = _pinned(partner)
    widened = _absorb_vouches(pinned, wire.get("key_vouches"))
    _verify_wire(widened, wire, envelope)
    # From here the sender is proven: a refusal is answered with a SIGNED
    # refusal receipt naming the document, which the sender's box verifies
    # and records against what it sent (phase 0 answered a bare error the
    # sender could not tell from a proxy's, and showed the document open).
    try:
        return _inbound_verified(base, me, partner, raw, wire, envelope, widened)
    except Refusal as refusal:
        if doc_type in ex.DOCUMENT_TYPES and ex.valid_id(envelope.get("id")):
            refusal.extra["refusal"] = _signed_refusal(base, me, envelope, refusal)
        raise


def _signed_refusal(base: str, me: Mapping[str, Any], envelope: Mapping[str, Any],
                    refusal: Refusal) -> dict[str, Any]:
    receipt = {"dron_receipt": ex.DRON_DOCUMENT_VERSION, "document_id": _text(envelope.get("id")),
               "document_type": _text(envelope.get("type")), "sender": _text(envelope.get("sender")),
               "recipient": _text(me["domain"]),
               "envelope_sha256": ex.sha256_hex(ex.canonical(envelope)),
               "received_at": ex.utc_stamp(), "status": "refused", "code": refusal.code,
               "reason": refusal.message[:500]}
    return {"receipt": receipt, "signature": _sign(base, ex.receipt_message(receipt)),
            "key_vouches": _vouches(base)}


def _inbound_verified(base: str, me: Mapping[str, Any], partner: Mapping[str, Any], raw: str,
                      wire: Mapping[str, Any], envelope: Mapping[str, Any],
                      widened: dict[str, str]) -> dict[str, Any]:
    sender = _text(envelope.get("sender"))
    doc_type = envelope.get("type")
    if envelope.get("recipient") != _text(me["domain"]):
        raise Refusal(400, "wrong_recipient", "The document is addressed to another box.")
    try:
        ex.validate_envelope(envelope)
    except ex.EnvelopeError as exc:
        raise Refusal(422, "invalid_document", "The document is not well formed.",
                      problems=exc.problems) from exc
    _pin(base, partner, widened)

    if doc_type == "connection_accept":
        if _text(partner.get("status")) == "requested":
            object_records.update_collection_record(
                "trading_partners", partner["id"],
                {"status": "connected", "connected_at": ex.utc_stamp(), "last_error": "",
                 "disconnected_by": "", "disconnect_reason": ""},
                base_dir=base, actor=ACTOR)
        return {"status": 200, "ok": True, "connected": True}
    if doc_type == "connection_end":
        return _inbound_connection_end(base, partner, envelope)
    if doc_type == "document_refusal":
        return _inbound_document_refusal(base, partner, wire, envelope)

    if doc_type not in _types(partner.get("receive_types")):
        raise Refusal(403, "type_not_allowed",
                      f"This box does not accept {doc_type} documents from {sender}.")
    if doc_type not in _types(me.get("document_types")):
        raise Refusal(403, "type_not_allowed", f"This box does not accept {doc_type} documents.")
    return _store(base, me, partner, raw, wire, envelope)


def _inbound_connection_end(base: str, partner: Mapping[str, Any],
                            envelope: Mapping[str, Any]) -> dict[str, Any]:
    """The partner ended the relationship. Recorded as disconnected BY THEM,
    with their reason, so this box refuses their documents, stops sending
    them ours (delivery and send both re-read the row) and shows why. A
    notice older than the connection it would end is refused: a captured
    notice from an earlier relationship cannot end a new one."""
    made = ex.parse_stamp(envelope.get("created_at"))
    since = ex.parse_stamp(partner.get("connected_at")) or ex.parse_stamp(partner.get("requested_at"))
    if made and since and made < since:
        raise Refusal(409, "stale_notice", "This notice predates the connection it would end.")
    reason = _text((envelope.get("body") or {}).get("reason"))[:300]
    object_records.update_collection_record(
        "trading_partners", partner["id"],
        {"status": "disconnected", "disconnected_at": ex.utc_stamp(), "disconnected_by": "them",
         "disconnect_reason": reason,
         "last_error": f"{partner['domain']} ended the connection"
                       + (f": {reason}" if reason else ".")}, base_dir=base, actor=ACTOR)
    return {"status": 200, "ok": True, "disconnected": True}


def _related_record_note(base: str, collection: str, record_id: str, note: str) -> None:
    """Show what the partner said on the record a document was made from (an
    invoice reads "refused by partner: ..."), where its schema has the place
    for it. Best effort: the outbox row is the record of the refusal."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base)
    except (object_schemas.SchemaNotFoundError, object_collections.CollectionNotFoundError):
        return
    if not any(f.get("name") == "exchange_status" for f in schema.get("fields") or []):
        return
    try:
        object_records.update_collection_record(collection, record_id,
                                                {"exchange_status": note[:500]}, base_dir=base,
                                                actor=ACTOR, preserve_read_only=True)
    except (object_records.RecordNotFoundError, object_records.RecordLockedError,
            object_records.InvalidRecordPayloadError, object_records.CheckRefusedError):
        pass


def _record_refusal(base: str, row: Mapping[str, Any], partner_domain: str, code: str,
                    reason: str, evidence: Mapping[str, Any]) -> dict[str, Any]:
    note = f"Refused by {partner_domain}: {reason}" + (f" ({code})" if code else "")
    updated = object_records.update_collection_record(
        "exchange_outbox", row["id"],
        {"status": "refused", "refused_at": ex.utc_stamp(), "refusal_reason": note[:500],
         "refusal": json.dumps(evidence, sort_keys=True, ensure_ascii=False),
         "last_error": note[:500], "updated_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)
    _related_record_note(base, _text(row.get("source_collection")),
                         _text(row.get("source_record_id")), note)
    return updated


def _inbound_document_refusal(base: str, partner: Mapping[str, Any], wire: Mapping[str, Any],
                              envelope: Mapping[str, Any]) -> dict[str, Any]:
    """The partner refused a document we delivered (a person there decided:
    "this invoice is not ours", "wrong prices"). Recorded against our outbox
    row -- status refused, the reason, and the signed notice as evidence --
    and on the record it was made from, and shown as attention here."""
    body = envelope.get("body") or {}
    row = _outbox_source(base, _text(body.get("document_id")), _text(partner["domain"]))
    if not row or _text(row.get("envelope_sha256")) != _text(body.get("envelope_sha256")):
        raise Refusal(404, "unknown_document", "This box sent no such document to you.")
    if _text(row.get("status")) == "refused":
        return {"status": 200, "ok": True, "duplicate": True}
    _record_refusal(base, row, _text(partner["domain"]), _text(body.get("code")),
                    _text(body.get("reason")),
                    {"envelope": dict(envelope), "signature": dict(wire["signature"])})
    return {"status": 200, "ok": True, "recorded": True}


def _inbound_connection_request(base: str, me: Mapping[str, Any], wire: Mapping[str, Any],
                                envelope: Mapping[str, Any]) -> dict[str, Any]:
    """A stranger asking to connect. Verified against the keys in the profile
    it carries (which proves it holds them, not that it is that domain: the
    operator's accept checks the domain). Nothing is fetched now."""
    sender = _text(envelope.get("sender"))
    try:
        ex.validate_envelope(envelope)
    except ex.EnvelopeError as exc:
        raise Refusal(422, "invalid_document", "Not a well-formed request.",
                      problems=exc.problems) from exc
    if envelope.get("recipient") != _text(me["domain"]):
        raise Refusal(400, "wrong_recipient", "The request is addressed to another box.")
    claimed = (envelope.get("body") or {}).get("profile")
    if not isinstance(claimed, Mapping) or claimed.get("domain") != sender \
            or not ex.endpoint_on_domain(claimed.get("exchange_endpoint"), sender):
        raise Refusal(400, "bad_profile", "The request carries no profile for its sender.")
    pinned = {k["key_id"]: k["public_key"] for k in _profile_keys(claimed)}
    _verify_wire(pinned, wire, envelope)
    existing = partner_by_domain(base, sender)
    if existing and _text(existing.get("status")) == "connected":
        return {"status": 200, "ok": True, "message": "Already connected."}
    if not existing and sum(1 for r in partners(base)
                            if _text(r.get("status")) == "pending") >= MAX_PENDING_REQUESTS:
        raise Refusal(429, "too_many_requests", "This box has too many unanswered requests.")
    fields = {
        "domain": sender, "company_name": _text(claimed.get("company_name"))[:200],
        "status": "pending", "initiated_by": "them",
        "exchange_endpoint": claimed["exchange_endpoint"],
        "pinned_keys": json.dumps([]),
        "request_key_id": _text(wire["signature"].get("key_id")),
        "profile": json.dumps(claimed, sort_keys=True),
        "receive_types": ",".join(ex.DOCUMENT_TYPES), "send_types": ",".join(ex.DOCUMENT_TYPES),
        "requested_at": ex.utc_stamp(), "last_error": "",
    }
    if existing:
        object_records.update_collection_record("trading_partners", existing["id"], fields,
                                                base_dir=base, actor=ACTOR)
    else:
        object_records.create_collection_record(
            "trading_partners", {"id": object_ids.new_uuid4(), **fields},
            base_dir=base, actor=ACTOR)
    return {"status": 202, "ok": True,
            "message": "Request received; it waits for this box's operator to accept."}


def _inbox_row(base: str, sender: str, document_id: str) -> dict[str, Any] | None:
    for row in _rows("exchange_inbox", base):
        if _text(row.get("sender")) == sender and _text(row.get("document_id")) == document_id:
            return row
    return None


def _duplicate(row: Mapping[str, Any], envelope_sha: str) -> dict[str, Any]:
    if _text(row.get("envelope_sha256")) != envelope_sha:
        raise Refusal(409, "id_reused",
                      "A different document was already received under this id.")
    stored = _json(row.get("receipt"), {})
    return {"status": 200, "ok": True, "duplicate": True, **stored}


def _store(base: str, me: Mapping[str, Any], partner: Mapping[str, Any], raw: str,
           wire: Mapping[str, Any], envelope: Mapping[str, Any]) -> dict[str, Any]:
    sender = _text(envelope["sender"])
    document_id = _text(envelope["id"])
    envelope_sha = ex.sha256_hex(ex.canonical(envelope))
    existing = _inbox_row(base, sender, document_id)
    if existing:
        return _duplicate(existing, envelope_sha)
    received_at = ex.utc_stamp()
    receipt = {"dron_receipt": ex.DRON_DOCUMENT_VERSION, "document_id": document_id,
               "document_type": envelope["type"], "sender": sender,
               "recipient": _text(me["domain"]), "envelope_sha256": envelope_sha,
               "received_at": received_at, "status": "stored"}
    signed = {"receipt": receipt, "signature": _sign(base, ex.receipt_message(receipt)),
              "key_vouches": _vouches(base)}
    row = {
        "id": object_ids.new_uuid4(), "sender": sender, "recipient": _text(me["domain"]),
        "partner_id": partner["id"], "document_id": document_id,
        "document_type": envelope["type"], "envelope_sha256": envelope_sha,
        "key_id": _text(wire["signature"].get("key_id")), "raw_body": raw,
        "received_at": received_at, "receipt": json.dumps(signed, sort_keys=True),
        "integrity": "verified", "mapping_status": "pending", "mapping_reason": "",
        "mapped_collection": "", "mapped_record_id": "",
        "owner_id": _text(partner.get("local_owner_id")),
    }
    try:
        stored = object_records.create_collection_record("exchange_inbox", row, base_dir=base,
                                                         actor=ACTOR)
    except object_records.UniqueConstraintError:
        # Another delivery of the same document won the race inside the lock.
        existing = _inbox_row(base, sender, document_id)
        if existing:
            return _duplicate(existing, envelope_sha)
        raise
    map_document(base, stored, envelope, partner)
    return {"status": 200, "ok": True, "duplicate": False, **signed}


# --- mapping (reactions after the write) ------------------------------------------------

def _partner_access(base: str, partner: Mapping[str, Any]) -> object_access.Access:
    return object_access.Access(
        {"user_id": f"exchange-partner:{partner['domain']}", "roles": [PARTNER_ROLE]},
        base_dir=base)


def _decimal_text(value: Any) -> str:
    try:
        number = Decimal(_text(value) or "0")
    except InvalidOperation:
        number = Decimal(0)
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "") else text


def _set_mapping(base: str, inbox_id: str, status: str, reason: str = "",
                 collection: str = "", record_id: str = "") -> dict[str, Any]:
    return object_records.update_collection_record(
        "exchange_inbox", inbox_id,
        {"mapping_status": status, "mapping_reason": reason[:2000],
         "mapped_collection": collection, "mapped_record_id": record_id,
         "updated_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)


class _Unmappable(Exception):
    pass


def map_document(base: str, inbox_row: Mapping[str, Any], envelope: Mapping[str, Any] | None = None,
                 partner: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Turn a stored document into business records. Never raises: what
    could not be done is written on the inbox row for a person."""
    if envelope is None:
        envelope = _json(inbox_row.get("raw_body"), {}).get("envelope") or {}
    partner = partner or _get("trading_partners", _text(inbox_row.get("partner_id")), base) or {}
    mapper = _MAPPERS.get(_text(inbox_row.get("document_type")))
    try:
        if mapper is None:
            raise _Unmappable(f"Nothing maps {inbox_row.get('document_type')} documents yet.")
        status, reason, collection, record_id = mapper(base, inbox_row, envelope, partner)
    except _Unmappable as exc:
        return _set_mapping(base, inbox_row["id"], NEEDS_ATTENTION, str(exc))
    except (object_records.InvalidRecordPayloadError, object_records.CheckRefusedError,
            object_records.UniqueConstraintError, object_records.RecordLockedError,
            ValueError) as exc:
        return _set_mapping(base, inbox_row["id"], NEEDS_ATTENTION,
                            f"Could not be turned into records: {str(exc)[:500]}")
    return _set_mapping(base, inbox_row["id"], status, reason, collection, record_id)


def _require_installed(base: str, *collections: str) -> None:
    missing = [c for c in collections if not _installed(c, base)]
    if missing:
        raise _Unmappable(f"Not installed on this box: {', '.join(missing)}.")


def _create_as_partner(base: str, access: object_access.Access, collection: str,
                       record: dict[str, Any], *, server_stamps: bool = False) -> dict[str, Any]:
    if not access.can("create", collection, record):
        raise _Unmappable(f"The partner principal may not create {collection} "
                          f"(app-exchange's rules decide what a document may become).")
    return object_records.create_collection_record(collection, record, base_dir=base,
                                                   actor=f"exchange:{access.user_id}",
                                                   preserve_read_only=server_stamps)


def _ref(envelope: Mapping[str, Any], doc_type: str) -> str:
    for ref in envelope.get("refs") or []:
        if isinstance(ref, Mapping) and ref.get("type") == doc_type:
            return _text(ref.get("id"))
    return ""


def _outbox_source(base: str, document_id: str, partner_domain: str) -> dict[str, Any] | None:
    """The outbox row of a document WE sent this partner, by document id."""
    for row in _rows("exchange_outbox", base):
        if _text(row.get("document_id")) == document_id \
                and _text(row.get("partner_domain")) == partner_domain:
            return row
    return None


def _lines_total(lines: list[Mapping[str, Any]]) -> int:
    return sum(int(line.get("line_extension_minor") or 0) for line in lines)


def _document_lines(body: Mapping[str, Any], owner: str) -> list[dict[str, Any]]:
    out = []
    for line in body.get("lines") or []:
        row = {"partner_line_id": _text(line.get("line_id"))[:128],
               "description": _text(line.get("description"))[:300],
               "quantity": _decimal_text(line.get("quantity")),
               "unit_code": _text(line.get("unit_code")) or ex.DEFAULT_UNIT_CODE,
               "unit_price_cents": str(int(line.get("unit_price_minor") or 0)),
               "tax_rate_bps": str(int(line.get("tax_rate_bps") or 0)),
               "owner_id": owner}
        amounts = object_lines.line_amounts(row)
        row["line_total_cents"] = str(amounts["line_total_cents"])
        row["line_tax_cents"] = str(amounts["line_tax_cents"])
        out.append(row)
    return out


def _map_purchase_order(base, inbox_row, envelope, partner):
    _require_installed(base, "orders", "order_lines")
    body = envelope["body"]
    access = _partner_access(base, partner)
    owner = _text(partner.get("local_owner_id"))
    order = {"id": object_ids.new_uuid4(), "doc_type": "sale",
             "number": _text(body["number"])[:100],
             "customer_name": (_text(partner.get("company_name")) or _text(partner["domain"]))[:200],
             "currency": body["currency"], "status": "draft",
             "order_date": body["issue_date"],
             "notes": (f"Received from {partner['domain']} as purchase order {body['number']} "
                       f"(exchange document {envelope['id']})."),
             "owner_id": owner,
             # A partner's purchase order is a back-office draft nobody has
             # confirmed: it must hold nothing on the shelf. Only checkout's
             # online orders reserve (object_reservations); stamped false
             # here explicitly rather than left to a default, so the stock
             # hold check and the storefront's "only N left" never count it.
             "reserves_stock": "false"}
    lines = _document_lines(body, owner)
    if not access.can("create", "order_lines", {**lines[0], "order_id": order["id"]}):
        raise _Unmappable("The partner principal may not create order_lines.")
    _create_as_partner(base, access, "orders", order, server_stamps=True)
    for line in lines:
        _create_as_partner(base, access, "order_lines", {"id": object_ids.new_uuid4(),
                                                          "order_id": order["id"], **line})
    # This writer stamps the totals itself (logic-decisions #9): the
    # change dispatcher that would run order_totals is off on a stock box.
    totals = object_lines.totals(lines)
    object_records.update_collection_record(
        "orders", order["id"],
        {"subtotal_cents": str(totals["subtotal_cents"]), "tax_cents": str(totals["tax_cents"]),
         "total_cents": str(totals["total_cents"])}, base_dir=base, actor=ACTOR)
    stated = body["totals"]
    if totals["total_cents"] != stated["payable_minor"]:
        return (NEEDS_ATTENTION,
                f"Draft order created, but its lines come to {totals['total_cents']} and the "
                f"purchase order says {stated['payable_minor']} ({body['currency']} minor units).",
                "orders", order["id"])
    return MAPPED, f"Draft sale order for {partner['domain']}'s {body['number']}.", "orders", order["id"]


def _map_order_confirmation(base, inbox_row, envelope, partner):
    body = envelope["body"]
    po_doc = _ref(envelope, "purchase_order")
    sent = _outbox_source(base, po_doc, _text(partner["domain"])) if po_doc else None
    if not sent:
        raise _Unmappable("This confirmation refers to no purchase order this box sent.")
    order = _get("orders", _text(sent.get("source_record_id")), base)
    if not order:
        raise _Unmappable("The purchase order it confirms is no longer on this box.")
    differences = []
    if body.get("response") != "accepted":
        differences.append(f"the seller's answer is {body.get('response')}")
    line_diffs = confirmation_differences(base, order, body)
    differences += [text for kind, text in line_diffs if kind["kind"] != "none"]
    caveat = "".join(f" Note: {text}." for kind, text in line_diffs if kind["kind"] == "none")
    if int(_text(order.get("total_cents")) or 0) != body["totals"]["payable_minor"]:
        differences.append(f"the confirmed total is {body['totals']['payable_minor']}, "
                           f"our order says {order.get('total_cents')}")
    if body.get("currency") != _text(order.get("currency")):
        differences.append(f"currency {body.get('currency')} vs ours {order.get('currency')}")
    if differences:
        return (NEEDS_ATTENTION, "Confirmed with differences: " + "; ".join(differences) + "."
                + caveat, "orders", order["id"])
    return (MAPPED, f"{partner['domain']} confirmed purchase order {order.get('number')} "
                    f"as ordered (their number {body['number']}).{caveat}", "orders", order["id"])


def _our_line_as_sent(base: str, line: Mapping[str, Any]) -> dict[str, Any]:
    """One of our order lines in the terms a document states it."""
    try:
        unit = _line_unit(base, line)
    except Refusal:
        unit = _text(line.get("unit_code")) or ex.DEFAULT_UNIT_CODE
    return {"quantity": _decimal_text(line.get("quantity") or "1"), "unit_code": unit,
            "unit_price_minor": _int_text(line.get("unit_price_cents"))
            + _int_text(line.get("modifier_cents"))}


def confirmation_differences(base: str, order: Mapping[str, Any],
                             body: Mapping[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """Every line-level difference between our purchase order as it stands
    and a seller's confirmation of it, as (what to do, words): changed lines
    (quantity, unit, price), lines rejected or missing, and lines the
    seller added. Our own computation, not the seller's line_status: the
    seller saying "accepted" proves nothing about the numbers. A
    confirmation from an engine that does not refer to our lines
    (no ref_line_id anywhere) is compared on its total only, and says so."""
    ours = {_text(l["id"]): l for l in _record_lines(base, "order_lines", "order_id",
                                                     _text(order["id"]))}
    theirs = [l for l in body.get("lines") or [] if isinstance(l, Mapping)]
    if not any(_text(l.get("ref_line_id")) for l in theirs):
        return [({"kind": "none"}, "the confirmation does not refer to our lines, so it was "
                                   "compared on its total only")]
    by_ref = {_text(l.get("ref_line_id")): l for l in theirs if _text(l.get("ref_line_id"))}
    out = []
    for line_id, line in sorted(ours.items(), key=lambda kv: _text(kv[1].get("description"))):
        name = _text(line.get("description"))
        answer = by_ref.get(line_id)
        if _same_quantity(line.get("quantity"), "0") and (
                answer is None or _text(answer.get("line_status")) == "rejected"):
            continue  # a line we already took off (an earlier accepted amendment)
        if answer is None or _text(answer.get("line_status")) == "rejected":
            out.append(({"kind": "rejected", "line_id": line_id},
                        f"line {name!r} rejected"))
            continue
        changes = _line_changes(_our_line_as_sent(base, line), answer)
        if changes:
            out.append(({"kind": "changed", "line_id": line_id, "answer": dict(answer)},
                        f"line {name!r}: " + ", ".join(changes)))
    for line in theirs:
        ref = _text(line.get("ref_line_id"))
        if not ref and _text(line.get("line_status")) != "rejected":
            out.append(({"kind": "added", "answer": dict(line)},
                        f"line {_text(line.get('description'))!r} added: "
                        f"{_decimal_text(line.get('quantity'))} "
                        f"{_text(line.get('unit_code')) or ex.DEFAULT_UNIT_CODE} at "
                        f"{line.get('unit_price_minor')}"))
        elif ref and ref not in ours:
            out.append(({"kind": "unknown", "answer": dict(line)},
                        f"line {_text(line.get('description'))!r} answers a line we never ordered"))
    return out


def _map_bill(base, inbox_row, envelope, partner, doc_type):
    _require_installed(base, "supplier_bills", "supplier_bill_lines")
    if doc_type == "credit_note":
        # A credit note is applied with the row it arrives with (below);
        # without the collection that holds that row it would read as one
        # more bill to pay, so it waits until app-bills has it.
        _require_installed(base, "supplier_bill_credits")
    body = envelope["body"]
    access = _partner_access(base, partner)
    owner = _text(partner.get("local_owner_id"))
    po_id = ""
    po_doc = _ref(envelope, "purchase_order")
    if po_doc:
        sent = _outbox_source(base, po_doc, _text(partner["domain"]))
        po_id = _text(sent.get("source_record_id")) if sent else ""
    credited = ""
    problems = []
    invoice_doc = _ref(envelope, "invoice") if doc_type == "credit_note" else ""
    if invoice_doc:
        earlier = _inbox_row(base, _text(partner["domain"]), invoice_doc)
        if earlier and _text(earlier.get("mapped_collection")) == "supplier_bills":
            credited = _text(earlier.get("mapped_record_id"))
        credited_bill = _get("supplier_bills", credited, base) if credited else None
        if not credited_bill or _text(credited_bill.get("doc_type")) != "invoice":
            credited = ""
            problems.append("it credits an invoice this box holds no bill for, so the credit "
                            "stands on account until a person applies it")
        elif _text(credited_bill.get("currency")) != body["currency"]:
            credited = ""
            problems.append(f"it is in {body['currency']} and the bill it credits is in "
                            f"{credited_bill.get('currency')}, so the credit stands on account")
    totals = body["totals"]
    bill = {"id": object_ids.new_uuid4(), "doc_type": doc_type,
            "number": _text(body["number"])[:100],
            "supplier_name": (_text(partner.get("company_name")) or partner["domain"])[:200],
            "supplier_domain": partner["domain"], "currency": body["currency"],
            "issue_date": body["issue_date"], "due_date": _text(body.get("due_date")),
            "subtotal_cents": str(totals["line_extension_minor"]),
            "charge_cents": str(int(totals.get("charge_minor") or 0)),
            "tax_cents": str(totals["tax_minor"]), "total_cents": str(totals["payable_minor"]),
            "status": "received", "source": "exchange",
            "exchange_document_id": envelope["id"], "purchase_order_id": po_id,
            "credited_bill_id": credited, "owner_id": owner,
            "notes": f"Received from {partner['domain']} (exchange document {envelope['id']})."}
    _create_as_partner(base, access, "supplier_bills", bill)
    for line in body["lines"]:
        _create_as_partner(base, access, "supplier_bill_lines", {
            "id": object_ids.new_uuid4(), "bill_id": bill["id"],
            "description": _text(line["description"])[:300],
            "quantity": _decimal_text(line["quantity"]),
            "unit_code": _text(line.get("unit_code")) or ex.DEFAULT_UNIT_CODE,
            "unit_price_cents": str(line["unit_price_minor"]),
            "line_total_cents": str(line["line_extension_minor"]),
            "tax_rate_bps": str(int(line.get("tax_rate_bps") or 0)),
            "source": "exchange", "owner_id": owner})
    applied = ""
    if doc_type == "credit_note":
        # The credit is applied as the document says, in the same act that
        # records it: the bill it credits owes that much less, and the
        # credit note itself never reads as money we owe (its
        # credit_applied_cents equals its total). On account when it names
        # no bill we hold.
        _create_as_partner(base, access, "supplier_bill_credits", {
            "id": object_ids.new_uuid4(), "credit_bill_id": bill["id"], "bill_id": credited,
            "amount_cents": str(totals["payable_minor"]),
            "on_account": "false" if credited else "true",
            "source": "exchange", "owner_id": owner})
        if credited:
            after = _get("supplier_bills", credited, base) or {}
            applied = (f" Applied to bill {after.get('number')}, which now has "
                       f"{after.get('outstanding_cents')} outstanding.")
        else:
            applied = " The credit stands on account until it is applied to a bill."
    if _lines_total(body["lines"]) != totals["line_extension_minor"]:
        problems.append(f"its lines add up to {_lines_total(body['lines'])}, its total says "
                        f"{totals['line_extension_minor']}")
    expected = totals["line_extension_minor"] + int(totals.get("charge_minor") or 0) \
        + totals["tax_minor"]
    if expected != totals["payable_minor"]:
        problems.append(f"lines, charges and tax come to {expected}, payable says "
                        f"{totals['payable_minor']}")
    if po_doc and not po_id:
        problems.append("it names a purchase order this box never sent")
    word = "credit note" if doc_type == "credit_note" else "bill"
    if problems:
        return (NEEDS_ATTENTION, f"Supplier {word} recorded as received, but " + "; ".join(problems)
                + ". It was not changed: it is the supplier's document." + applied,
                "supplier_bills", bill["id"])
    if doc_type == "credit_note":
        return (MAPPED, f"Supplier credit note {body['number']} from {partner['domain']}."
                + applied, "supplier_bills", bill["id"])
    return (MAPPED, f"Supplier {word} {body['number']} from {partner['domain']}, waiting for a "
                    f"person to approve it. Nothing pays it automatically.", "supplier_bills",
            bill["id"])


def _map_invoice(base, inbox_row, envelope, partner):
    return _map_bill(base, inbox_row, envelope, partner, "invoice")


def _map_credit_note(base, inbox_row, envelope, partner):
    return _map_bill(base, inbox_row, envelope, partner, "credit_note")


def _settled_invoices(base: str, envelope: Mapping[str, Any],
                      partner: Mapping[str, Any]) -> list[tuple[dict[str, Any], int]]:
    out = []
    for item in envelope["body"]["settles"]:
        sent = _outbox_source(base, _text(item["document_id"]), _text(partner["domain"]))
        if not sent or _text(sent.get("source_collection")) != "invoices":
            raise _Unmappable(f"The remittance settles {item['document_id']}, which is not an "
                              f"invoice this box sent {partner['domain']}.")
        invoice = _get("invoices", _text(sent.get("source_record_id")), base)
        if not invoice:
            raise _Unmappable(f"The invoice sent as {item['document_id']} is no longer here.")
        if _text(invoice.get("currency")) != envelope["body"]["currency"]:
            raise _Unmappable(f"The remittance is in {envelope['body']['currency']}; invoice "
                              f"{invoice.get('number')} is in {invoice.get('currency')}.")
        out.append((invoice, int(item["amount_minor"])))
    return out


def _map_remittance(base, inbox_row, envelope, partner):
    """A remittance is the payer SAYING it paid; the bank statement is the
    proof (docs/box-to-box-exchange.md "Payments"). So it records nothing as
    received: it waits, as attention, for a person to confirm it against the
    bank, and confirm_remittance then records the payment under the
    payments collection's own rules (its overpayment check included)."""
    _require_installed(base, "invoices", "payments")
    settled = _settled_invoices(base, envelope, partner)
    body = envelope["body"]
    numbers = ", ".join(
        f"{inv.get('number')} ({amount}"
        + (f", a part payment: {inv.get('balance_due_cents')} outstanding, "
           f"{_int_text(inv.get('balance_due_cents')) - amount} left after it"
           if amount < _int_text(inv.get("balance_due_cents")) else "") + ")"
        for inv, amount in settled)
    return (AWAITING_CONFIRMATION,
            f"{partner['domain']} says it paid {body['paid_minor']} {body['currency']} on "
            f"{body['paid_on']} (reference {body.get('payment_reference') or 'none'}) for "
            f"{numbers}. Pending: confirm it against the bank statement to record the payment.",
            "invoices", settled[0][0]["id"])


def _map_receipt(base, inbox_row, envelope, partner):
    _require_installed(base, "orders")
    order = None
    for doc_type in ("order_confirmation", "purchase_order"):
        ref = _ref(envelope, doc_type)
        if not ref:
            continue
        if doc_type == "order_confirmation":
            sent = _outbox_source(base, ref, _text(partner["domain"]))
            order = _get("orders", _text(sent.get("source_record_id")), base) if sent else None
        else:
            earlier = _inbox_row(base, _text(partner["domain"]), ref)
            if earlier and _text(earlier.get("mapped_collection")) == "orders":
                order = _get("orders", _text(earlier.get("mapped_record_id")), base)
        if order:
            break
    if not order:
        raise _Unmappable("This goods receipt refers to no order of ours.")
    lines = envelope["body"]["lines"]
    summary = "; ".join(f"{l['description']}: {l['quantity_received']} received"
                        + (f", {l['quantity_rejected']} rejected" if l.get("quantity_rejected")
                           not in (None, "", "0") else "") for l in lines)
    return (MAPPED, f"{partner['domain']} received the goods on "
                    f"{envelope['body']['received_on']}: {summary}.", "orders", order["id"])


_MAPPERS = {
    "purchase_order": _map_purchase_order,
    "order_confirmation": _map_order_confirmation,
    "invoice": _map_invoice,
    "credit_note": _map_credit_note,
    "remittance": _map_remittance,
    "receipt": _map_receipt,
}


def remap(base: str, inbox_id: str) -> dict[str, Any]:
    """Try the mapping again (a package installed since, a rule changed).
    Only a row that needs attention and created nothing is retried, so a
    second attempt can never make a second order or bill."""
    row = _get("exchange_inbox", inbox_id, base)
    if not row:
        raise Refusal(404, "no_document", "No such inbox document.")
    if _text(row.get("mapping_status")) != NEEDS_ATTENTION or _text(row.get("mapped_record_id")):
        raise Refusal(409, "not_retryable",
                      "Only a document that needs attention and made no record is retried.")
    return {"ok": True, **map_document(base, row)}


def resolve_confirmation(base: str, inbox_id: str, identity_: Mapping[str, Any] | None, *,
                         decision: str, note: str = "") -> dict[str, Any]:
    """A person decides on a confirmation that differs from our order.

    accept: our purchase order becomes what the seller confirmed, through
    recorded changes -- each line write is made under this person's name
    (actor exchange-accept:<user>, in the change log beside every other
    write), changed lines take the confirmed quantity, unit and price,
    rejected lines go to quantity 0 (kept, so what we asked for stays
    visible), added lines are added, and the order's totals are stamped from
    its lines. The inbox row records who decided what, and when, and the
    differences that were applied. Nothing is applied that a person did not
    see: the differences are recomputed from the stored document against
    the order as it stands now.

    reject: nothing in our order changes; the decision is recorded the same
    way. (Telling the seller is a new document, not built yet.)

    Staff only, and only someone who may update the order."""
    if decision not in ("accept", "reject"):
        raise Refusal(400, "bad_decision", "decision is accept or reject.")
    row = _get("exchange_inbox", inbox_id, base)
    if not row or _text(row.get("document_type")) != "order_confirmation":
        raise Refusal(404, "no_document", "No such order confirmation.")
    if _text(row.get("mapping_status")) != NEEDS_ATTENTION or _text(row.get("resolution")) \
            or _text(row.get("mapped_collection")) != "orders":
        raise Refusal(409, "not_pending",
                      "Only a confirmation that differs from our order, and that nobody has "
                      "decided on yet, is accepted or rejected.")
    access = object_access.Access(identity_, base_dir=base)
    if not is_staff(access):
        raise Refusal(403, "not_allowed", "Deciding on a supplier's confirmation is for staff.")
    order = access.get("orders", _text(row.get("mapped_record_id")), action="update")
    if order is None:
        raise Refusal(404, "no_order", "No such order.")
    envelope = _json(row.get("raw_body"), {}).get("envelope") or {}
    body = envelope.get("body") or {}
    if body.get("currency") != _text(order.get("currency")):
        raise Refusal(409, "currency_mismatch",
                      "The confirmation is in another currency; it cannot be applied to this "
                      "order. Reject it and ask the seller.")
    differences = confirmation_differences(base, order, body)
    actor = f"exchange-accept:{access.user_id}"
    applied = []
    if decision == "accept":
        if any(d["kind"] in ("none", "unknown") for d, _ in differences):
            raise Refusal(409, "not_line_by_line",
                          "This confirmation cannot be applied line by line ("
                          + "; ".join(t for d, t in differences if d["kind"] in ("none", "unknown"))
                          + "). Change the order by hand, or reject it.")
        for change, text in differences:
            line = ({} if change["kind"] == "added" else
                    _get("order_lines", change["line_id"], base) or {})
            if change["kind"] != "added" and not access.can("update", "order_lines", line):
                raise Refusal(403, "not_allowed", f"You may not change {text}.")
        for change, text in differences:
            answer = change.get("answer") or {}
            if change["kind"] == "changed":
                line = _get("order_lines", change["line_id"], base) or {}
                object_records.update_collection_record(
                    "order_lines", change["line_id"],
                    {"quantity": _decimal_text(answer.get("quantity")),
                     "unit_code": _text(answer.get("unit_code")) or ex.DEFAULT_UNIT_CODE,
                     "unit_price_cents": str(int(answer.get("unit_price_minor") or 0)
                                             - _int_text(line.get("modifier_cents")))},
                    base_dir=base, actor=actor)
            elif change["kind"] == "rejected":
                object_records.update_collection_record(
                    "order_lines", change["line_id"], {"quantity": "0"}, base_dir=base, actor=actor)
            elif change["kind"] == "added":
                object_records.create_collection_record("order_lines", {
                    "id": object_ids.new_uuid4(), "order_id": order["id"],
                    "partner_line_id": _text(answer.get("line_id"))[:128],
                    "description": _text(answer.get("description"))[:300] or "item",
                    "quantity": _decimal_text(answer.get("quantity")),
                    "unit_code": _text(answer.get("unit_code")) or ex.DEFAULT_UNIT_CODE,
                    "unit_price_cents": str(int(answer.get("unit_price_minor") or 0)),
                    "tax_rate_bps": str(int(answer.get("tax_rate_bps") or 0)),
                    "owner_id": _text(order.get("owner_id"))}, base_dir=base, actor=actor)
            applied.append(text)
        lines = _record_lines(base, "order_lines", "order_id", _text(order["id"]))
        totals = line_derived_totals(order, lines)
        object_records.update_collection_record(
            "orders", order["id"], {k: str(v) for k, v in totals.items()}, base_dir=base,
            actor=actor)
        reason = (f"Amended confirmation {body.get('number')} accepted by {access.user_id}; our "
                  f"order now says what the seller confirmed ("
                  + ("; ".join(applied) or "no line changes") + f"), total {totals['total_cents']}.")
        if totals["total_cents"] != int((body.get("totals") or {}).get("payable_minor") or 0):
            reason += (f" Its total still differs from the confirmed "
                       f"{(body.get('totals') or {}).get('payable_minor')}: check document-level "
                       f"tax or charges.")
    else:
        reason = (f"Confirmation {body.get('number')} rejected by {access.user_id}"
                  + (f": {_text(note)[:300]}" if _text(note) else "")
                  + ". Our order was not changed. Differences: "
                  + ("; ".join(t for _, t in differences) or "none") + ".")
    object_records.update_collection_record(
        "exchange_inbox", inbox_id,
        {"mapping_status": MAPPED, "mapping_reason": reason[:2000],
         "resolution": "accepted" if decision == "accept" else "rejected",
         "resolved_by": access.user_id, "resolved_at": ex.utc_stamp(),
         "updated_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)
    return {"ok": True, "inbox_id": inbox_id, "resolution": decision + "ed",
            "order_id": order["id"], "applied": applied, "message": reason}


def confirm_remittance(base: str, inbox_id: str, identity_: Mapping[str, Any] | None, *,
                       received_on: str = "") -> dict[str, Any]:
    row = _get("exchange_inbox", inbox_id, base)
    if not row or _text(row.get("document_type")) != "remittance":
        raise Refusal(404, "no_document", "No such remittance.")
    if _text(row.get("mapping_status")) != AWAITING_CONFIRMATION:
        raise Refusal(409, "not_pending", "This remittance is not waiting for confirmation.")
    access = object_access.Access(identity_, base_dir=base)
    partner = _get("trading_partners", _text(row.get("partner_id")), base) or {}
    envelope = _json(row.get("raw_body"), {}).get("envelope") or {}
    try:
        settled = _settled_invoices(base, envelope, partner)
    except _Unmappable as exc:
        raise Refusal(409, "unmappable", str(exc)) from exc
    for invoice, amount in settled:
        if access.get("invoices", invoice["id"], action="update") is None:
            raise Refusal(404, "no_invoice", "No such invoice.")
        # What the invoice still owes after payments AND credits applied to
        # it (balance_due_cents): the payments hook's own ceiling knows
        # payments and refunds but not credit notes, so a remittance for the
        # full invoice after a credit would pass it and leave the customer
        # in credit by the amount we already credited.
        if amount > _int_text(invoice.get("balance_due_cents")):
            raise Refusal(409, "more_than_owed",
                          f"The remittance pays {amount} on invoice {invoice.get('number')}, which "
                          f"has {invoice.get('balance_due_cents')} outstanding after payments and "
                          f"credits. Ask the customer; nothing was recorded.")
    reference = f"exchange {envelope['id']}"[:120]
    existing = {(_text(p.get("invoice_id")), _text(p.get("reference")))
                for p in _rows("payments", base)}
    payments = []
    for invoice, amount in settled:
        if (invoice["id"], reference) in existing:
            continue
        payments.append({
            "id": object_ids.new_uuid4(), "invoice_id": invoice["id"],
            "amount_cents": str(amount), "method": "transfer",
            "received_on": _text(received_on) or envelope["body"]["paid_on"],
            "reference": reference, "status": "received",
            "notes": f"Remittance from {row.get('sender')}, confirmed by {access.user_id}.",
            "owner_id": _text(invoice.get("owner_id"))})
    # Recording a payment is staff's (app-payments 0.8.0: registered users
    # only read their own; role:manager creates). The customer who owns an
    # invoice may still update it, so the invoice check above would let them
    # record "money received" on their own bill -- the hole that release
    # closed. Asked of the policy for every payment, before anything is
    # written: a refusal writes nothing.
    for payment in payments:
        if not access.can("create", "payments", payment):
            raise Refusal(403, "not_allowed",
                          "Recording a payment is for staff; this account may not.")
    created = []
    for payment in payments:
        try:
            object_records.create_collection_record("payments", payment, base_dir=base,
                                                    actor=f"exchange:{access.user_id}")
        except (object_records.CheckRefusedError, object_records.InvalidRecordPayloadError) as exc:
            raise Refusal(409, "payment_refused", f"The payment was refused: {exc}") from exc
        created.append(payment["id"])
    _set_mapping(base, inbox_id, MAPPED,
                 f"Confirmed against the bank by {access.user_id}; payments recorded.",
                 "invoices", settled[0][0]["id"])
    return {"ok": True, "payments": created}


# --- outbound ----------------------------------------------------------------------------

def _record_lines(base: str, collection: str, fk: str, parent_id: str) -> list[dict[str, Any]]:
    return [row for row in _rows(collection, base) if _text(row.get(fk)) == parent_id]


def _line_unit(base: str, line: Mapping[str, Any]) -> str:
    """The Rec 20 code a line is sent with: the line's own unit_code; else
    its product's unit, as a code; else C62 ("one", a count), which is what
    a free-text line with no unit has always meant. A product whose unit
    names nothing this box can code is refused rather than sent as C62:
    that silent "one" is how ten kilograms became ten of something."""
    own = _text(line.get("unit_code"))
    if own:
        code = ex.unit_code_for(own) or (own if ex.valid_unit_code(own) else None)
        if not code:
            raise Refusal(409, "unknown_unit",
                          f"The line {_text(line.get('description'))!r} has unit {own!r}, which "
                          f"is not a UN/ECE Rec 20 code this box knows (KGM, C62, LTR, XBG ...).")
        return code
    product_id = _text(line.get("product_id"))
    product = _get("products", product_id, base) if product_id else None
    unit = _text((product or {}).get("unit"))
    if not unit:
        return ex.DEFAULT_UNIT_CODE
    code = ex.unit_code_for(unit)
    if not code:
        raise Refusal(409, "unknown_unit",
                      f"The line {_text(line.get('description'))!r} is for a product sold by "
                      f"{unit!r}, which has no UN/ECE Rec 20 code here. Set the line's unit_code "
                      f"(KGM kilogram, C62 one, LTR litre, XBG bag, ...) or the product's unit "
                      f"to a known one, then send again.")
    return code


def _int_text(value: Any) -> int:
    try:
        return int(_text(value) or 0)
    except ValueError:
        return 0


def line_derived_totals(record: Mapping[str, Any],
                        lines: list[Mapping[str, Any]]) -> dict[str, int]:
    """What the totals handlers (order_totals, invoice_totals) would stamp on
    this record, by their rule exactly: subtotal is the lines; tax is the
    lines' tax when any line states a rate, else the document's own stored
    tax (tax computed once over the whole sale lives only there, and a fold
    that cannot see it must not replace it -- AGENTS.md); total is the two."""
    folded = object_lines.totals(lines)
    states_rate = any(_int_text(line.get("tax_rate_bps")) for line in lines)
    tax = folded["tax_cents"] if states_rate else _int_text(record.get("tax_cents"))
    return {"subtotal_cents": folded["subtotal_cents"], "tax_cents": tax,
            "total_cents": folded["subtotal_cents"] + tax}


def _settle_totals(base: str, collection: str, record: dict[str, Any],
                   lines: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Make the totals a document is sent with correct, whether or not the
    totals handlers run on this box (they are reactions, off on a stock
    install). The two-company simulation stamped every total by hand; a box
    that did not would have sent an invoice for 0.

    - The stored total agrees with the lines (the handlers ran, or somebody
      kept it right): sent as it is.
    - Nothing was ever stamped (total blank or 0): this writer stamps what
      the handler would have (logic-decisions #9: a storage-level writer
      performs its own reactions), then sends it. Nothing is lost: there
      was no number to replace.
    - A total that DISAGREES with the lines is refused, naming both: one of
      them is wrong and only a person knows which (a line edited after the
      total, or a total typed by hand). Sending either would put a number
      in the other company's books that ours cannot reproduce.
    """
    if not lines:
        raise Refusal(409, "no_lines", "This record has no lines, so there is nothing to send.")
    derived = line_derived_totals(record, lines)
    stored = _int_text(record.get("total_cents"))
    if stored == derived["total_cents"]:
        return record
    if stored == 0 and _int_text(record.get("subtotal_cents")) == 0:
        changes = {k: str(v) for k, v in derived.items()}
        try:
            updated = object_records.update_collection_record(collection, record["id"], changes,
                                                              base_dir=base, actor=ACTOR)
        except (object_records.RecordLockedError, object_records.InvalidRecordPayloadError,
                object_records.CheckRefusedError) as exc:
            raise Refusal(409, "totals_not_stamped",
                          f"The totals could not be stamped before sending: {exc}") from exc
        return {**record, **updated}
    raise Refusal(409, "totals_disagree",
                  f"This record's total is {stored} but its lines come to "
                  f"{derived['total_cents']} ({_text(record.get('currency'))} minor units: lines "
                  f"{derived['subtotal_cents']}, tax {derived['tax_cents']}). The totals handlers "
                  f"are probably off (DBBASIC_ENABLE_EVENT_HANDLERS / "
                  f"DBBASIC_ENABLE_CHANGE_DISPATCH), so the total was not recomputed when a line "
                  f"changed. Correct the lines or set the total to {derived['total_cents']}, then "
                  f"send again.", lines_total=derived["total_cents"], stored_total=stored)


def _priced_body(base: str, record: Mapping[str, Any], lines: list[Mapping[str, Any]], *,
                 date_field: str) -> dict[str, Any]:
    out_lines = []
    for line in lines:
        amounts = object_lines.line_amounts(line)
        # The net unit price (UBL PriceAmount): a per-unit modifier ("oat
        # milk +60c") is part of what one unit costs, so quantity x price
        # reproduces the line at the other end.
        unit_price = _int_text(line.get("unit_price_cents")) + _int_text(line.get("modifier_cents"))
        entry = {"line_id": _text(line["id"]), "description": _text(line.get("description")),
                 "quantity": _decimal_text(line.get("quantity") or "1"),
                 "unit_code": _line_unit(base, line),
                 "unit_price_minor": unit_price,
                 "line_extension_minor": amounts["line_total_cents"]}
        if _text(line.get("tax_rate_bps")):
            entry["tax_rate_bps"] = _int_text(line["tax_rate_bps"])
        out_lines.append(entry)
    derived = line_derived_totals(record, lines)
    totals = {"line_extension_minor": derived["subtotal_cents"], "tax_minor": derived["tax_cents"],
              "payable_minor": derived["total_cents"]}
    body = {"number": _text(record.get("number")),
            "issue_date": _text(record.get(date_field)) or _now().date().isoformat(),
            "currency": _text(record.get("currency")) or "USD",
            "lines": out_lines, "totals": totals}
    if _text(record.get("due_date")):
        body["due_date"] = _text(record["due_date"])
    return body


def _same_quantity(a: Any, b: Any) -> bool:
    try:
        return Decimal(_text(a) or "0") == Decimal(_text(b) or "0")
    except InvalidOperation:
        return _text(a) == _text(b)


def _line_changes(asked: Mapping[str, Any], answered: Mapping[str, Any]) -> list[str]:
    """What differs between a line as asked for and as answered, in words:
    quantity, unit and unit price, the three things a confirmation commits."""
    out = []
    unit_a = _text(asked.get("unit_code")) or ex.DEFAULT_UNIT_CODE
    unit_b = _text(answered.get("unit_code")) or ex.DEFAULT_UNIT_CODE
    if not _same_quantity(asked.get("quantity"), answered.get("quantity")):
        out.append(f"quantity {_decimal_text(asked.get('quantity'))} -> "
                   f"{_decimal_text(answered.get('quantity'))}")
    if unit_a != unit_b:
        out.append(f"unit {unit_a} -> {unit_b}")
    if int(asked.get("unit_price_minor") or 0) != int(answered.get("unit_price_minor") or 0):
        out.append(f"unit price {asked.get('unit_price_minor')} -> {answered.get('unit_price_minor')}")
    return out


def _confirm_lines(body: dict[str, Any], origin: Mapping[str, Any] | None,
                   lines: list[Mapping[str, Any]], requested: str) -> None:
    """Answer the buyer's purchase order line by line (UBL OrderResponse
    LineResponse): each of our lines names the buyer's line it answers
    (ref_line_id) and says accepted, changed or added; each of the buyer's
    lines we no longer have is answered rejected with quantity 0. The
    document's response is derived from the lines -- a seller who says
    "accepted" while a line changed is refused, because the buyer's box
    compares the lines and would flag it anyway, and the two answers would
    disagree in a signed document."""
    asked = {}
    if origin:
        envelope = _json(origin.get("raw_body"), {}).get("envelope") or {}
        asked = {_text(l.get("line_id")): l for l in (envelope.get("body") or {}).get("lines") or []
                 if isinstance(l, Mapping)}
    answered = set()
    for entry, line in zip(body["lines"], lines):
        ref = _text(line.get("partner_line_id"))
        if ref and ref in asked:
            answered.add(ref)
            entry["ref_line_id"] = ref
            entry["line_status"] = "changed" if _line_changes(asked[ref], entry) else "accepted"
        else:
            entry["line_status"] = "added"
    for ref, line in asked.items():
        if ref in answered or not ex.valid_id(ref):
            continue
        body["lines"].append({
            "line_id": f"rejected-{ref}"[:128], "ref_line_id": ref,
            "description": _text(line.get("description")) or "item", "quantity": "0",
            "unit_code": _text(line.get("unit_code")) or ex.DEFAULT_UNIT_CODE,
            "unit_price_minor": int(line.get("unit_price_minor") or 0),
            "line_extension_minor": 0, "line_status": "rejected"})
    statuses = {l["line_status"] for l in body["lines"]}
    derived = ("rejected" if statuses == {"rejected"} else
               "accepted" if statuses == {"accepted"} else "amended")
    if requested and requested != derived:
        raise Refusal(409, "response_disagrees",
                      f"The lines say this order is {derived} (line by line: "
                      + ", ".join(sorted(statuses)) + f"), not {requested}. Send it as {derived}, "
                      f"or change the lines first.", derived=derived)
    body["response"] = derived


def _inbox_for_record(base: str, collection: str, record_id: str) -> dict[str, Any] | None:
    for row in _rows("exchange_inbox", base):
        if _text(row.get("mapped_collection")) == collection \
                and _text(row.get("mapped_record_id")) == record_id:
            return row
    return None


def _sent_for_record(base: str, collection: str, record_id: str,
                     doc_type: str) -> dict[str, Any] | None:
    for row in _rows("exchange_outbox", base):
        if (_text(row.get("source_collection")) == collection
                and _text(row.get("source_record_id")) == record_id
                and _text(row.get("document_type")) == doc_type):
            return row
    return None


def _compose(base: str, collection: str, record: Mapping[str, Any],
             requested: Mapping[str, Any]) -> tuple[str, str, dict[str, Any], list[dict[str, str]]]:
    """(document type, partner domain or "", body, refs) for one record."""
    rid = _text(record["id"])
    refs: list[dict[str, str]] = []
    partner = ""
    if collection == "orders":
        lines = _record_lines(base, "order_lines", "order_id", rid)
        if _text(record.get("doc_type")) != "purchase" and _text(requested.get("response")) == "rejected":
            # Rejecting the whole order: every line the buyer asked for is
            # answered "rejected" and nothing is payable.
            lines = []
        else:
            record = _settle_totals(base, "orders", dict(record), lines)
        body = _priced_body(base, record, lines, date_field="order_date")
        if _text(record.get("doc_type")) == "purchase":
            return "purchase_order", partner, body, refs
        origin = _inbox_for_record(base, "orders", rid)
        if origin and _text(origin.get("document_type")) == "purchase_order":
            partner = _text(origin["sender"])
            refs.append({"id": _text(origin["document_id"]), "type": "purchase_order"})
        _confirm_lines(body, origin, lines, _text(requested.get("response")))
        return "order_confirmation", partner, body, refs
    if collection == "invoices":
        if _text(record.get("doc_type")) == "quote":
            raise Refusal(409, "not_sendable", "A quote is not a document this exchange sends.")
        lines = _record_lines(base, "invoice_lines", "invoice_id", rid)
        record = _settle_totals(base, "invoices", dict(record), lines)
        body = _priced_body(base, record, lines, date_field="issue_date")
        doc_type = "credit_note" if _text(record.get("doc_type")) == "credit_note" else "invoice"
        order_id = _text(record.get("source_order_id"))
        origin = _inbox_for_record(base, "orders", order_id) if order_id else None
        if origin and _text(origin.get("document_type")) == "purchase_order":
            partner = _text(origin["sender"])
            refs.append({"id": _text(origin["document_id"]), "type": "purchase_order"})
        credits = _text(requested.get("credits_invoice_id")) or _text(record.get("credits_invoice_id"))
        if doc_type == "credit_note" and credits:
            sent = _sent_for_record(base, "invoices", credits, "invoice")
            if not sent:
                raise Refusal(409, "not_sent", "The invoice this credits was never sent.")
            credited = _get("invoices", credits, base) or {}
            if _text(credited.get("currency")) != body["currency"]:
                raise Refusal(409, "currency_mismatch",
                              f"The credit note is in {body['currency']}; the invoice it credits "
                              f"is in {credited.get('currency')}.")
            partner = partner or _text(sent["partner_domain"])
            refs.append({"id": _text(sent["document_id"]), "type": "invoice"})
            _cite_credited_lines(base, body, lines, credits)
        return doc_type, partner, body, refs
    if collection == "supplier_bills":
        raise Refusal(409, "send_the_payment",
                      "A remittance says how much was paid on each bill, so it is sent from the "
                      "payment, not the bill: record what you paid in supplier_payments (one line "
                      "per bill in supplier_payment_lines, any amount up to what the bill still "
                      "owes) and send that (collection: supplier_payments).")
    if collection == "supplier_payments":
        return _compose_remittance(base, record)
    if collection == "receipts":
        if _text(record.get("status")) != "received":
            raise Refusal(409, "not_received", "A goods receipt is sent once it is received.")
        lines = _record_lines(base, "receipt_lines", "receipt_id", rid)
        if not lines:
            raise Refusal(409, "no_lines", "This receipt has no lines.")
        body = {"received_on": _text(record.get("received_on")) or _now().date().isoformat(),
                "lines": [{"line_id": _text(l["id"]), "description": _text(l.get("description")) or "item",
                           "quantity_received": _decimal_text(l.get("quantity_received")),
                           "quantity_rejected": _decimal_text(l.get("quantity_rejected"))}
                          for l in lines]}
        sent = _sent_for_record(base, "orders", _text(record.get("order_id")), "purchase_order")
        if sent:
            partner = _text(sent["partner_domain"])
            refs.append({"id": _text(sent["document_id"]), "type": "purchase_order"})
        return "receipt", partner, body, refs
    raise Refusal(400, "not_sendable", f"Nothing is sent from {collection} records.")


def _cite_credited_lines(base: str, body: dict[str, Any], lines: list[Mapping[str, Any]],
                         credited_invoice_id: str) -> None:
    """A credit-note line that says which line of the credited invoice it
    gives back (invoice_lines.credits_line_id: app-counter stamps it, staff
    may set it on a hand-made one) is sent with ref_line_id naming that line
    -- its line_id in the invoice document the customer's box already holds.
    A line naming no line, or a line of some other invoice, is sent without
    one rather than pointing at something the other box never received."""
    credited = {_text(l["id"]) for l in _record_lines(base, "invoice_lines", "invoice_id",
                                                       credited_invoice_id)}
    for entry, line in zip(body["lines"], lines):
        ref = _text(line.get("credits_line_id"))
        if ref and ref in credited and ex.valid_id(ref):
            entry["ref_line_id"] = ref


def _compose_remittance(base: str, payment: Mapping[str, Any]
                        ) -> tuple[str, str, dict[str, Any], list[dict[str, str]]]:
    """A remittance from one supplier payment: exactly what was paid on each
    bill, which may be less than the bill (60% of it) and may span several
    bills of one supplier. Refused, naming the fix, when a line could not
    honestly be told to the supplier: a bill that did not come through the
    exchange (the supplier's box would not know it), bills of two suppliers
    or currencies in one payment, a bill nobody approved, or a payment that
    takes a bill past what it owes after credits."""
    lines = _record_lines(base, "supplier_payment_lines", "payment_id", _text(payment["id"]))
    if not lines:
        raise Refusal(409, "no_lines", "This payment has no lines: add one per bill it pays.")
    currency = _text(payment.get("currency"))
    per_bill: dict[str, int] = {}
    bills: dict[str, dict[str, Any]] = {}
    for line in lines:
        bill = _get("supplier_bills", _text(line.get("bill_id")), base)
        if not bill:
            raise Refusal(409, "no_bill", f"Payment line {line['id']} names no bill on this box.")
        if _text(bill.get("source")) != "exchange" or not _text(bill.get("exchange_document_id")):
            raise Refusal(409, "not_exchanged",
                          f"Bill {bill.get('number')} did not arrive through the exchange, so the "
                          f"supplier's box would not know what it pays.")
        if _text(bill.get("doc_type")) != "invoice":
            raise Refusal(409, "not_an_invoice",
                          f"{bill.get('number')} is a credit note; it is applied, not paid.")
        if _text(bill.get("status")) not in ("approved", "paid"):
            raise Refusal(409, "not_approved",
                          f"Bill {bill.get('number')} is {bill.get('status')}: a bill is paid once "
                          f"a person approved it.")
        if _text(bill.get("currency")) != currency:
            raise Refusal(409, "currency_mismatch",
                          f"The payment is in {currency}; bill {bill.get('number')} is in "
                          f"{bill.get('currency')}.")
        bills[bill["id"]] = bill
        per_bill[bill["id"]] = per_bill.get(bill["id"], 0) + _int_text(line.get("amount_cents"))
    domains = {_text(b.get("supplier_domain")) for b in bills.values()}
    if len(domains) != 1:
        raise Refusal(409, "several_suppliers",
                      "One remittance goes to one supplier; this payment pays bills of "
                      + ", ".join(sorted(domains)) + ".")
    for bill_id, bill in bills.items():
        if _int_text(bill.get("outstanding_cents")) < 0:
            raise Refusal(409, "overpaid",
                          f"Bill {bill.get('number')} would be paid past what it owes: "
                          f"{bill.get('total_cents')} billed, {bill.get('credited_cents') or 0} "
                          f"credited, {bill.get('paid_cents')} paid. Correct the payment line.")
    settles = [{"document_id": _text(bills[b]["exchange_document_id"]),
                "number": _text(bills[b].get("number")), "amount_minor": amount}
               for b, amount in sorted(per_bill.items(), key=lambda kv: _text(bills[kv[0]].get("number")))]
    body = {"currency": currency, "paid_minor": sum(per_bill.values()),
            "paid_on": _text(payment.get("paid_on")) or _now().date().isoformat(),
            "payment_reference": _text(payment.get("payment_reference")),
            "settles": settles}
    refs = [{"id": item["document_id"], "type": "invoice"} for item in settles]
    return "remittance", domains.pop(), body, refs


def _after_send(base: str, collection: str, record: Mapping[str, Any], doc_type: str,
                document_id: str, body: Mapping[str, Any], refs: list[Mapping[str, str]],
                credited_invoice_id: str) -> None:
    """What sending a document makes true in our own books, written by this
    writer in the same act (logic-decisions #9), after the signed document
    exists and never before:

    - a remittance freezes the payment it was made from, and its lines: the
      supplier has been told, so it is a fact both companies hold;
    - a credit note is applied as it says -- to the invoice it credits, or on
      the customer's account -- so the customer's box and ours reduce the
      same invoice by the same amount, and the credit note itself never
      reads as a balance due."""
    if collection == "supplier_payments":
        object_records.update_collection_record(
            "supplier_payments", record["id"],
            {"remitted": "true", "remittance_document_id": document_id},
            base_dir=base, actor=ACTOR, preserve_read_only=True)
        for line in _record_lines(base, "supplier_payment_lines", "payment_id", _text(record["id"])):
            object_records.update_collection_record(
                "supplier_payment_lines", line["id"], {"remitted": "true"},
                base_dir=base, actor=ACTOR, preserve_read_only=True)
    elif doc_type == "credit_note" and _installed("invoice_credits", base):
        if any(_text(r.get("credit_note_id")) == _text(record["id"])
               for r in _rows("invoice_credits", base)):
            return
        object_records.create_collection_record("invoice_credits", {
            "id": object_ids.new_uuid4(), "credit_note_id": _text(record["id"]),
            "invoice_id": credited_invoice_id,
            "amount_cents": str(body["totals"]["payable_minor"]),
            "applied_on": _text(body.get("issue_date")) or _now().date().isoformat(),
            "source": "exchange", "owner_id": _text(record.get("owner_id"))},
            base_dir=base, actor=ACTOR)


def send(base: str, identity_: Mapping[str, Any] | None, *, collection: str, record_id: str,
         partner_domain: str = "", requested: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Make the signed document for one business record and queue it.
    Staff only (is_staff), and only a record they may update."""
    me = require_identity(base)
    ex._ed25519()
    access = object_access.Access(identity_, base_dir=base)
    if not is_staff(access):
        raise Refusal(403, "not_allowed",
                      "Sending a document to a trading partner is for staff.")
    collection, record_id = _text(collection), _text(record_id)
    try:
        record = access.get(collection, record_id, action="update")
    except object_collections.CollectionNotFoundError:
        record = None
    if record is None:
        raise Refusal(404, "no_record", "No such record.")
    doc_type, derived, body, refs = _compose(base, collection, record, requested or {})
    domain = _text(partner_domain).lower() or derived
    if not domain:
        raise Refusal(400, "no_partner", "Name the partner to send this to (partner).")
    partner = partner_by_domain(base, domain)
    if not partner or _text(partner.get("status")) != "connected":
        raise Refusal(409, "not_connected", f"{domain} is not a connected trading partner.")
    if doc_type not in _types(partner.get("send_types")):
        raise Refusal(403, "type_not_allowed", f"Sending {doc_type} to {domain} is switched off.")
    already = _sent_for_record(base, collection, record_id, doc_type)
    if already:
        raise Refusal(409, "already_sent",
                      f"This record was already sent as {already['document_id']}; corrections "
                      f"are new documents (a credit note), not a second copy.",
                      document_id=already["document_id"], outbox_id=already["id"])
    document_id = f"doc-{object_ids.new_uuid4()}"
    try:
        envelope, signature = _signed_envelope(base, doc_id=document_id, doc_type=doc_type,
                                               sender=_text(me["domain"]), recipient=domain,
                                               body=body, refs=refs)
    except ex.EnvelopeError as exc:
        # Our own record does not make a well-formed document (no lines, a
        # date or currency missing): say what, rather than fail the request.
        raise Refusal(409, "not_sendable", "This record does not make a well-formed document: "
                      + "; ".join(exc.problems) + ".", problems=exc.problems) from exc
    row = {"id": object_ids.new_uuid4(), "document_id": document_id, "document_type": doc_type,
           "partner_domain": domain, "source_collection": collection, "source_record_id": record_id,
           "envelope": json.dumps({"envelope": envelope, "signature": signature}, sort_keys=True,
                                  ensure_ascii=False),
           "envelope_sha256": ex.sha256_hex(ex.canonical(envelope)), "status": "queued",
           "attempts": "0", "next_attempt_at": "", "last_error": "", "receipt": "",
           "receipt_verified": "false", "owner_id": access.user_id}
    try:
        object_records.create_collection_record("exchange_outbox", row, base_dir=base, actor=ACTOR)
    except object_records.UniqueConstraintError as exc:
        raise Refusal(409, "already_sent", "This record was already sent.") from exc
    credited = ""
    if doc_type == "credit_note" and any(ref.get("type") == "invoice" for ref in refs):
        # _compose found it sent (it is the invoice the document refers to).
        credited = (_text((requested or {}).get("credits_invoice_id"))
                    or _text(record.get("credits_invoice_id")))
    _after_send(base, collection, record, doc_type, document_id, body, refs, credited)
    return {"ok": True, "document_id": document_id, "document_type": doc_type,
            "outbox_id": row["id"], "partner": domain, "status": "queued"}


def refuse_document(base: str, inbox_id: str, identity_: Mapping[str, Any] | None, *,
                    reason: str) -> dict[str, Any]:
    """A person refuses a document a partner delivered ("not our order",
    "these prices were never agreed"): the sender is told with a signed
    document_refusal naming the document by id and hash, which its box
    records against what it sent; here the inbox row records the decision
    and a bill made from a refused invoice is disputed. Nothing is recorded
    unless the sender was told, so the two boxes never disagree about
    whether a document was refused. Staff only."""
    me = require_identity(base)
    reason = _text(reason)[:500]
    if not reason:
        raise Refusal(400, "no_reason", "Say why the document is refused; the sender is told.")
    row = _get("exchange_inbox", inbox_id, base)
    if not row:
        raise Refusal(404, "no_document", "No such inbox document.")
    if _text(row.get("resolution")):
        raise Refusal(409, "already_decided", f"This document was already {row['resolution']}.")
    if _text(row.get("document_type")) == "remittance" \
            and _text(row.get("mapping_status")) != AWAITING_CONFIRMATION:
        raise Refusal(409, "already_recorded", "A confirmed remittance is a recorded payment.")
    access = object_access.Access(identity_, base_dir=base)
    if not is_staff(access):
        raise Refusal(403, "not_allowed", "Refusing a partner's document is for staff.")
    partner = _get("trading_partners", _text(row.get("partner_id")), base) or {}
    if _text(partner.get("status")) != "connected":
        raise Refusal(409, "not_connected", "That partner is no longer connected.")
    envelope, signature = _signed_envelope(
        base, doc_id=f"refusal-{object_ids.new_uuid4()}", doc_type="document_refusal",
        sender=_text(me["domain"]), recipient=_text(partner["domain"]),
        refs=[{"id": _text(row["document_id"]), "type": _text(row["document_type"])}],
        body={"document_id": _text(row["document_id"]),
              "envelope_sha256": _text(row["envelope_sha256"]),
              "code": "refused_by_person", "reason": reason})
    status, reply = _post(_text(partner["exchange_endpoint"]), _wire(base, envelope, signature))
    if not 200 <= status < 300:
        why = reply.get("error") if isinstance(reply, Mapping) else ""
        raise Refusal(502, "not_delivered",
                      f"{partner['domain']} could not be told ({status}: {why}); nothing was "
                      f"recorded. Try again.")
    object_records.update_collection_record(
        "exchange_inbox", inbox_id,
        {"mapping_status": MAPPED, "resolution": "refused", "resolved_by": access.user_id,
         "resolved_at": ex.utc_stamp(),
         "mapping_reason": f"Refused by {access.user_id}: {reason}. {partner['domain']} was told."[:2000],
         "updated_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)
    if _text(row.get("mapped_collection")) == "supplier_bills" and _text(row.get("mapped_record_id")):
        bill = _get("supplier_bills", _text(row["mapped_record_id"]), base) or {}
        if _text(bill.get("status")) == "received":
            object_records.update_collection_record(
                "supplier_bills", bill["id"], {"status": "disputed"}, base_dir=base,
                actor=f"exchange-refuse:{access.user_id}")
    return {"ok": True, "inbox_id": inbox_id, "resolution": "refused", "told": partner["domain"]}


def _due(row: Mapping[str, Any], now: datetime) -> bool:
    if _text(row.get("status")) != "queued":
        return False
    when = ex.parse_stamp(row.get("next_attempt_at"))
    return when is None or when <= now


def backoff_seconds(attempts: int) -> int:
    return int(min(RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), RETRY_MAX_SECONDS))


def _check_receipt(base: str, partner: Mapping[str, Any], row: Mapping[str, Any],
                   answer: Any, me: Mapping[str, Any], *, status: str = "stored") -> str:
    """'' when the answer is a receipt for exactly this document, signed by a
    key pinned for this partner; otherwise what is wrong with it."""
    if not isinstance(answer, Mapping):
        return "the answer was not JSON"
    receipt, signature = answer.get("receipt"), answer.get("signature")
    if not isinstance(receipt, Mapping) or not isinstance(signature, Mapping):
        return "the answer carried no signed receipt"
    expected = {"dron_receipt": ex.DRON_DOCUMENT_VERSION, "document_id": row["document_id"],
                "sender": _text(me["domain"]), "recipient": row["partner_domain"],
                "envelope_sha256": row["envelope_sha256"], "status": status}
    for key, value in expected.items():
        if receipt.get(key) != value:
            return f"the receipt's {key} does not match"
    pinned = _absorb_vouches(_pinned(partner), answer.get("key_vouches"))
    if signature.get("key_id") not in pinned:
        return "the receipt is signed with a key not pinned for this partner"
    if not ex.verify(pinned[signature["key_id"]], ex.receipt_message(receipt), signature):
        return "the receipt's signature does not verify"
    _pin(base, partner, pinned)
    return ""


def deliver_one(base: str, row: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    me = require_identity(base)
    attempts = int(_text(row.get("attempts")) or 0) + 1
    update: dict[str, Any] = {"attempts": str(attempts), "updated_at": ex.utc_stamp(now)}
    partner = partner_by_domain(base, _text(row.get("partner_domain")))
    if not partner or _text(partner.get("status")) != "connected":
        update.update(status="dead", last_error="The partner is not connected.")
        return object_records.update_collection_record("exchange_outbox", row["id"], update,
                                                       base_dir=base, actor=ACTOR)
    stored = _json(row.get("envelope"), {})
    wire = _wire(base, stored["envelope"], stored["signature"])
    try:
        status, answer = ex.request_json("POST", _text(partner["exchange_endpoint"]), wire)
    except ex.TransportError as exc:
        status, answer = 0, {"error": str(exc)}
    update["last_status_code"] = str(status)
    if 200 <= status < 300:
        problem = _check_receipt(base, partner, row, answer, me)
        if problem:
            update.update(status="dead", last_error=f"Delivered, but {problem}.")
        else:
            update.update(status="delivered", delivered_at=ex.utc_stamp(now), last_error="",
                          receipt=json.dumps(answer, sort_keys=True), receipt_verified="true")
    elif status and 400 <= status < 500 and status not in (408, 425, 429):
        reason = answer.get("error") if isinstance(answer, Mapping) else ""
        signed = answer.get("refusal") if isinstance(answer, Mapping) else None
        if isinstance(signed, Mapping) and not _check_receipt(base, partner, row, signed, me,
                                                              status="refused"):
            object_records.update_collection_record("exchange_outbox", row["id"], update,
                                                    base_dir=base, actor=ACTOR)
            receipt = signed["receipt"]
            return _record_refusal(base, row, _text(partner["domain"]),
                                   _text(receipt.get("code")), _text(receipt.get("reason")),
                                   dict(signed))
        update.update(status="dead", last_error=f"Refused by the partner ({status}): {reason}"[:500])
    else:
        reason = answer.get("error") if isinstance(answer, Mapping) else ""
        update["last_error"] = f"No delivery ({status or 'no answer'}): {reason}"[:500]
        if attempts >= MAX_ATTEMPTS:
            update["status"] = "dead"
        else:
            update["next_attempt_at"] = ex.utc_stamp(now + timedelta(seconds=backoff_seconds(attempts)))
    return object_records.update_collection_record("exchange_outbox", row["id"], update,
                                                   base_dir=base, actor=ACTOR)


def deliver_due(base: str, *, now: datetime | None = None, limit: int = 50) -> dict[str, Any]:
    """The daemon's pass: every due outbox row, oldest first."""
    now = now or _now()
    if identity(base) is None:
        return {"ok": True, "attempted": 0, "note": "exchange not configured"}
    due = sorted((r for r in _rows("exchange_outbox", base) if _due(r, now)),
                 key=lambda r: _text(r.get("created_at")))[:limit]
    results = {"delivered": 0, "retrying": 0, "dead": 0}
    for row in due:
        after = deliver_one(base, row, now)
        status = _text(after.get("status"))
        results["delivered" if status == "delivered" else "dead" if status == "dead"
                else "retrying"] += 1
    return {"ok": True, "attempted": len(due), **results}


def requeue(base: str, outbox_id: str) -> dict[str, Any]:
    row = _get("exchange_outbox", outbox_id, base)
    if not row:
        raise Refusal(404, "no_document", "No such outbox document.")
    if _text(row.get("status")) != "dead":
        raise Refusal(409, "not_dead", "Only a document whose delivery stopped is queued again.")
    object_records.update_collection_record(
        "exchange_outbox", outbox_id,
        {"status": "queued", "attempts": "0", "next_attempt_at": "", "updated_at": ex.utc_stamp()},
        base_dir=base, actor=ACTOR)
    return {"ok": True, "outbox_id": outbox_id, "status": "queued"}
