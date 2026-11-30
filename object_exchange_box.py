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
attention queue. No document type has a mapper yet, so every document
received lands there, verified and stored, for a person.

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
    try:
        object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return False
    return True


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


def disconnect(base: str, partner_id: str) -> dict[str, Any]:
    row = _get("trading_partners", partner_id, base)
    if not row:
        raise Refusal(404, "no_partner", "No such partner.")
    object_records.update_collection_record(
        "trading_partners", partner_id,
        {"status": "disconnected", "disconnected_at": ex.utc_stamp()}, base_dir=base, actor=ACTOR)
    return {"ok": True, "partner_id": partner_id, "status": "disconnected",
            "message": "Documents from this partner are refused from now on."}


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
    if doc_type == "connection_accept":
        if not partner or _text(partner.get("status")) not in ("requested", "connected"):
            raise _refuse_not_partner()
    elif not partner or _text(partner.get("status")) != "connected":
        raise _refuse_not_partner()

    pinned = _pinned(partner)
    widened = _absorb_vouches(pinned, wire.get("key_vouches"))
    _verify_wire(widened, wire, envelope)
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
                {"status": "connected", "connected_at": ex.utc_stamp(), "last_error": ""},
                base_dir=base, actor=ACTOR)
        return {"status": 200, "ok": True, "connected": True}

    if doc_type not in _types(partner.get("receive_types")):
        raise Refusal(403, "type_not_allowed",
                      f"This box does not accept {doc_type} documents from {sender}.")
    if doc_type not in _types(me.get("document_types")):
        raise Refusal(403, "type_not_allowed", f"This box does not accept {doc_type} documents.")
    return _store(base, me, partner, raw, wire, envelope)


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


_MAPPERS: dict = {}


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


# --- outbound ----------------------------------------------------------------------------

def _record_lines(base: str, collection: str, fk: str, parent_id: str) -> list[dict[str, Any]]:
    return [row for row in _rows(collection, base) if _text(row.get(fk)) == parent_id]


def _priced_body(record: Mapping[str, Any], lines: list[Mapping[str, Any]], *,
                 date_field: str) -> dict[str, Any]:
    out_lines = []
    for line in lines:
        amounts = object_lines.line_amounts(line)
        entry = {"line_id": _text(line["id"]), "description": _text(line.get("description")),
                 "quantity": _decimal_text(line.get("quantity") or "1"), "unit_code": "C62",
                 "unit_price_minor": int(_text(line.get("unit_price_cents")) or 0),
                 "line_extension_minor": amounts["line_total_cents"]}
        if _text(line.get("tax_rate_bps")):
            entry["tax_rate_bps"] = int(_text(line["tax_rate_bps"]) or 0)
        out_lines.append(entry)
    folded = object_lines.totals(lines)
    lines_total = folded["subtotal_cents"]
    tax = int(_text(record.get("tax_cents")) or 0)
    payable = int(_text(record.get("total_cents")) or 0)
    charge = payable - lines_total - tax
    totals = {"line_extension_minor": lines_total, "tax_minor": tax, "payable_minor": payable}
    if charge:
        totals["charge_minor"] = charge
    body = {"number": _text(record.get("number")),
            "issue_date": _text(record.get(date_field)) or _now().date().isoformat(),
            "currency": _text(record.get("currency")) or "USD",
            "lines": out_lines, "totals": totals}
    if _text(record.get("due_date")):
        body["due_date"] = _text(record["due_date"])
    return body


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
        body = _priced_body(record, lines, date_field="order_date")
        if _text(record.get("doc_type")) == "purchase":
            return "purchase_order", partner, body, refs
        origin = _inbox_for_record(base, "orders", rid)
        if origin and _text(origin.get("document_type")) == "purchase_order":
            partner = _text(origin["sender"])
            refs.append({"id": _text(origin["document_id"]), "type": "purchase_order"})
        body["response"] = _text(requested.get("response")) or "accepted"
        return "order_confirmation", partner, body, refs
    if collection == "invoices":
        lines = _record_lines(base, "invoice_lines", "invoice_id", rid)
        body = _priced_body(record, lines, date_field="issue_date")
        doc_type = "credit_note" if _text(record.get("doc_type")) == "credit_note" else "invoice"
        if _text(record.get("doc_type")) == "quote":
            raise Refusal(409, "not_sendable", "A quote is not a document this exchange sends.")
        order_id = _text(record.get("source_order_id"))
        origin = _inbox_for_record(base, "orders", order_id) if order_id else None
        if origin and _text(origin.get("document_type")) == "purchase_order":
            partner = _text(origin["sender"])
            refs.append({"id": _text(origin["document_id"]), "type": "purchase_order"})
        credits = _text(requested.get("credits_invoice_id"))
        if doc_type == "credit_note" and credits:
            sent = _sent_for_record(base, "invoices", credits, "invoice")
            if not sent:
                raise Refusal(409, "not_sent", "The invoice this credits was never sent.")
            partner = partner or _text(sent["partner_domain"])
            refs.append({"id": _text(sent["document_id"]), "type": "invoice"})
        return doc_type, partner, body, refs
    if collection == "supplier_bills":
        if _text(record.get("status")) != "paid":
            raise Refusal(409, "not_paid", "A remittance is sent for a bill a person marked paid.")
        if _text(record.get("source")) != "exchange" or not _text(record.get("exchange_document_id")):
            raise Refusal(409, "not_exchanged", "This bill did not arrive through the exchange.")
        total = int(_text(record.get("total_cents")) or 0)
        body = {"currency": _text(record.get("currency")), "paid_minor": total,
                "paid_on": _text(record.get("paid_on")) or _now().date().isoformat(),
                "payment_reference": _text(record.get("payment_reference")),
                "settles": [{"document_id": _text(record["exchange_document_id"]),
                             "number": _text(record.get("number")), "amount_minor": total}]}
        refs.append({"id": _text(record["exchange_document_id"]), "type": "invoice"})
        return "remittance", _text(record.get("supplier_domain")), body, refs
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


def send(base: str, identity_: Mapping[str, Any] | None, *, collection: str, record_id: str,
         partner_domain: str = "", requested: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Make the signed document for one business record and queue it."""
    me = require_identity(base)
    ex._ed25519()
    access = object_access.Access(identity_, base_dir=base)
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
    envelope, signature = _signed_envelope(base, doc_id=document_id, doc_type=doc_type,
                                           sender=_text(me["domain"]), recipient=domain,
                                           body=body, refs=refs)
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
    return {"ok": True, "document_id": document_id, "document_type": doc_type,
            "outbox_id": row["id"], "partner": domain, "status": "queued"}


def _due(row: Mapping[str, Any], now: datetime) -> bool:
    if _text(row.get("status")) != "queued":
        return False
    when = ex.parse_stamp(row.get("next_attempt_at"))
    return when is None or when <= now


def backoff_seconds(attempts: int) -> int:
    return int(min(RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), RETRY_MAX_SECONDS))


def _check_receipt(base: str, partner: Mapping[str, Any], row: Mapping[str, Any],
                   answer: Any, me: Mapping[str, Any]) -> str:
    """'' when the answer is a receipt for exactly this document, signed by a
    key pinned for this partner; otherwise what is wrong with it."""
    if not isinstance(answer, Mapping):
        return "the answer was not JSON"
    receipt, signature = answer.get("receipt"), answer.get("signature")
    if not isinstance(receipt, Mapping) or not isinstance(signature, Mapping):
        return "the answer carried no signed receipt"
    expected = {"dron_receipt": ex.DRON_DOCUMENT_VERSION, "document_id": row["document_id"],
                "sender": _text(me["domain"]), "recipient": row["partner_domain"],
                "envelope_sha256": row["envelope_sha256"], "status": "stored"}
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
