"""action_exchange_send -- send a business record to a trading partner.

POST {collection, record_id, partner?, response?, credits_invoice_id?}

Makes the signed document for one record and queues it in exchange_outbox;
the daemon delivers it (system_exchange_deliver). What a record becomes:

- an orders row of doc_type purchase -> purchase_order (name the partner);
- an orders row of doc_type sale -> order_confirmation (to the partner whose
  purchase order it came from; `response` accepted | rejected | amended);
- an invoices row -> invoice, or credit_note for doc_type credit_note
  (to the partner whose purchase order the invoice's source order came
  from, or the one named; `credits_invoice_id` refers a credit note to the
  invoice it credits);
- a supplier_bills row a person marked paid -> remittance (to the supplier
  it came from);
- a receipts row (app-receiving) that is received -> receipt (to the
  supplier of its purchase order).

Sending commits the business, so the caller must be staff (an admin, the
owner role or role:manager; a plain registered user is a customer, who owns
the orders and invoices checkout raises for them) AND allowed to UPDATE the
record (object_access). One document per record and type:
a second send is refused naming the first. The partner must be connected
and the type switched on for sending to them.
"""

import object_exchange
import object_exchange_box as box


def POST(request):
    try:
        return box.send(box.base_dir(), request.get("_identity"),
                        collection=request.get("collection") or "",
                        record_id=request.get("record_id") or "",
                        partner_domain=request.get("partner") or "",
                        requested=request)
    except box.Refusal as refusal:
        return refusal.answer()
    except object_exchange.ExchangeUnavailable as exc:
        return {"status": 409, "code": "exchange_unavailable", "error": str(exc)}
