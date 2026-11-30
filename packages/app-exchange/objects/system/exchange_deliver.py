"""system_exchange_deliver -- the daemon's delivery pass over exchange_outbox.

Declared as a schedule in app-exchange's manifest (every three minutes): every
queued document whose next attempt has come is posted to its partner with a
freshly signed delivery stamp; a verified receipt marks it delivered, a
refusal stops it (`dead`, the attention queue exchange_undelivered), and no
answer schedules the next attempt with exponential backoff
(object_exchange_box.deliver_due). Time-driven, so it belongs to the daemon
(docs/logic-decisions.md #2). Retrying is safe: the receiver stores a
document once by its id, and the call is not paid.

POST = EVENT: the scheduler calls POST and the dispatcher EVENT (AGENTS.md).
"""

import object_exchange
import object_exchange_box as box


def EVENT(request):
    try:
        return box.deliver_due(box.base_dir())
    except object_exchange.ExchangeUnavailable as exc:
        return {"status": 409, "code": "exchange_unavailable", "error": str(exc)}
    except box.Refusal as refusal:
        return refusal.answer()


POST = EVENT
