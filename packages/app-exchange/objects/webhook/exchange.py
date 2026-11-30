"""webhook_exchange -- the exchange endpoint: a partner's box delivers here.

POST /webhooks/exchange, the core raw-body route: the exact bytes that
arrived are what object_exchange_box.inbound verifies and, once every check
passes, stores verbatim in exchange_inbox. Unauthenticated by nature (the
caller is another company's server, not a user), so authenticity is the
signatures against keys pinned for a connected partner; a public execute
rule lets the request reach this object and nothing else. The answer is the
signed receipt, or a refusal with a stable code; nothing from the request is
reflected back.
"""

import object_exchange_box as box


def POST(request):
    return box.inbound(box.base_dir(), request.get("_raw_body"))
