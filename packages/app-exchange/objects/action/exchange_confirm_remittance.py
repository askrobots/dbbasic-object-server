"""action_exchange_confirm_remittance -- a remittance checked against the bank.

POST {inbox_id, received_on?}

A remittance from a partner is the payer saying it paid; the bank statement
is the proof (docs/box-to-box-exchange.md, "Payments"). Received, it waits in
the inbox as awaiting_confirmation (the attention queue
remittances_to_confirm). A person who has seen the money arrive confirms it
here, and the payment is recorded then: one payments row per invoice it
settles, under the payments collection's own rules (its locked overpayment
check refuses a payment that would take an invoice past what it is worth).
The caller must be allowed to update each invoice AND to create the payment
(app-payments gives that to role:manager; the customer who owns an invoice
may not record money received on it), asked of the policy for every payment
before anything is written. A second confirmation is
refused, and the payment's reference names the document, so nothing is
recorded twice.
"""

import object_exchange_box as box


def POST(request):
    try:
        return box.confirm_remittance(box.base_dir(), request.get("inbox_id") or "",
                                      request.get("_identity"),
                                      received_on=request.get("received_on") or "")
    except box.Refusal as refusal:
        return refusal.answer()
