"""action_exchange_resolve -- a person decides on a document a partner sent.

POST {inbox_id, decision: accept | reject | refuse, note?}

refuse (any document, with a note saying why): the sender is told with a
signed document_refusal naming the document, which its box records against
what it sent ("Refused by <us>: <why>" on its invoice or order, attention
there); here the decision is recorded and a bill made from a refused invoice
is disputed. Nothing is recorded unless the sender was told.

accept and reject are for an order confirmation that differs:

A seller's order confirmation is compared with our purchase order line by
line (quantity, unit, unit price; lines rejected, missing or added) and,
when anything differs, waits in the inbox as needs_attention with every
difference listed. Nothing changes our order until a person decides here:

- accept: our purchase order becomes what the seller confirmed, through
  recorded changes. Each line write carries this person's name in the change
  log (actor exchange-accept:<user>); rejected lines go to quantity 0 and
  stay visible; added lines are added; the order's totals are stamped from
  its lines. The differences are recomputed from the stored, signed document
  against the order as it stands now, so what is applied is what was shown.
- reject: our order stays as it is.

Either way the inbox row records the decision, who made it and when, and
leaves the attention queue. Staff only (an admin, the owner role or
role:manager) who may update the order -- the object checks both, because
every write it makes is a trusted storage-level write.
"""

import object_exchange
import object_exchange_box as box


def POST(request):
    try:
        if str(request.get("decision") or "") == "refuse":
            return box.refuse_document(box.base_dir(), request.get("inbox_id") or "",
                                       request.get("_identity"),
                                       reason=str(request.get("note") or ""))
        return box.resolve_confirmation(box.base_dir(), request.get("inbox_id") or "",
                                        request.get("_identity"),
                                        decision=str(request.get("decision") or ""),
                                        note=str(request.get("note") or ""))
    except box.Refusal as refusal:
        return refusal.answer()
    except object_exchange.ExchangeUnavailable as exc:
        return {"status": 409, "code": "exchange_unavailable", "error": str(exc)}
