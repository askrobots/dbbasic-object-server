"""action_exchange_admin -- the operator's side of the exchange.

POST {op, ...}. Only an admin or a user with the `owner` role (checked here
as well as by the execute rule, because every write below is a trusted
storage-level write and this object is the gate):

- check: what this box needs to trade, each with its fix in plain words --
  the trading name, the key and where its backup is, the daemon and the
  scheduler, the totals reactions, who holds the owner and manager roles,
  partners waiting, packages missing. Changes nothing.
- setup {domain, company_name, document_types?}: name this box and make its
  first key. The domain cannot be changed afterwards.
- record_key_backup {where}: say where the private key file is backed up
  (the box cannot see it; the check reports it).
- rotate_key: a new active key vouched for by the old one; the old key is
  listed as retired and its private half deleted.
- connect {domain}: fetch the partner's profile from its own domain, pin its
  keys and send it a signed connection request.
- accept {partner_id}: accept a pending request (checks that the key it was
  signed with is the one the requester's domain publishes), connect, and
  tell the partner. Accepting again resends the acceptance.
- disconnect {partner_id, reason?}: refuse everything from this partner from
  now on, and tell them (a signed connection_end; their box records us as
  disconnected, with the reason).
- set_types {partner_id, receive_types?, send_types?}: which document types
  may cross in each direction.
- remap {inbox_id}: try mapping a document that needs attention again.
- requeue {outbox_id}: send a document whose delivery stopped again.
"""

import object_exchange
import object_exchange_box as box


def POST(request):
    base = box.base_dir()
    op = str(request.get("op") or "")
    try:
        access = box.require_manager(request.get("_identity"), base)
        if op == "check":
            return box.readiness(base)
        if op == "record_key_backup":
            return box.record_key_backup(base, str(request.get("where") or ""))
        if op == "setup":
            types = request.get("document_types")
            if isinstance(types, str):
                types = [t.strip() for t in types.split(",") if t.strip()]
            return {"ok": True, "profile": box.setup(
                base, domain=request.get("domain") or "",
                company_name=request.get("company_name") or "",
                document_types=types or None)}
        if op == "rotate_key":
            return box.rotate_key(base)
        if op == "connect":
            return box.connect(base, request.get("domain") or "", local_owner=access.user_id)
        if op == "accept":
            return box.accept(base, request.get("partner_id") or "", local_owner=access.user_id)
        if op == "disconnect":
            return box.disconnect(base, request.get("partner_id") or "",
                                  reason=str(request.get("reason") or ""))
        if op == "set_types":
            return box.set_types(base, request.get("partner_id") or "",
                                 receive_types=request.get("receive_types"),
                                 send_types=request.get("send_types"))
        if op == "remap":
            return box.remap(base, request.get("inbox_id") or "")
        if op == "requeue":
            return box.requeue(base, request.get("outbox_id") or "")
        return {"status": 400, "error": f"Unknown op {op!r}."}
    except box.Refusal as refusal:
        return refusal.answer()
    except object_exchange.ExchangeUnavailable as exc:
        return {"status": 409, "code": "exchange_unavailable", "error": str(exc)}
