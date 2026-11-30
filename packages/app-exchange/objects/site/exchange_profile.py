"""site_exchange_profile -- this box's public exchange profile.

Served by the core route GET /.well-known/dbbasic (object_server), which
runs this object when it is installed and answers 404 when it is not. The
profile is what a partner fetches before it trusts us: our domain, company
name, exchange endpoint, the public keys (active and retired, with their key
ids and the vouches that chain a rotation), the document types we accept and
the DRON document version, signed by the active key. Public by design (a
rule grants execute to everyone); it carries no secret. A box with no
identity yet answers 404; one whose private key is missing answers 409
naming what to do, rather than publishing a profile it cannot sign.
"""

import object_exchange
import object_exchange_box as box


def GET(request):
    try:
        return box.profile(box.base_dir())
    except box.Refusal as refusal:
        answer = refusal.answer()
        return {"status": 404 if refusal.code == "not_configured" else answer["status"],
                "error": answer["error"], "code": answer["code"]}
    except object_exchange.ExchangeUnavailable as exc:
        return {"status": 409, "code": "exchange_unavailable", "error": str(exc)}
