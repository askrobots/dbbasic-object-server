"""action_exchange_resolve -- decide on a supplier's confirmation that differs.

POST {inbox_id, decision: accept | reject, note?}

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

import object_exchange_box as box


def POST(request):
    try:
        return box.resolve_confirmation(box.base_dir(), request.get("inbox_id") or "",
                                        request.get("_identity"),
                                        decision=str(request.get("decision") or ""),
                                        note=str(request.get("note") or ""))
    except box.Refusal as refusal:
        return refusal.answer()
