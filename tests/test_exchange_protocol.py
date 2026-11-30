"""Box-to-box exchange, the protocol: profile, partners, inbound checks, delivery.

Two companies' boxes run in this process (tests/exchange_harness.py), each a
real ASGI app over its own data directory, wired by an in-process transport;
no socket is opened. Every refusal named in docs/box-to-box-exchange.md is
provoked with a request built the way an attacker or a broken partner would
build it, and the answer and what was (not) stored are both checked, because
a check that answers 403 and stores the document anyway is no check.
"""

from __future__ import annotations

import builtins
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

import object_exchange as ex
import object_exchange_box as xbox
from exchange_harness import connect, two_companies

BASE = ["app-orders"]


def create(box, collection, record, user="owner"):
    status, body = box.call(user, "POST", f"/collections/{collection}/records", record)
    assert status == 201, (collection, status, body)
    return body["record"]


def purchase_order(box, number="PO-1042", lines=((12, 1850, "Widget"),)):
    order = create(box, "orders", {
        "doc_type": "purchase", "number": number, "customer_name": "Supplier Ltd",
        "currency": "EUR", "order_date": "2026-12-01", "status": "draft"})
    total = 0
    for quantity, price, description in lines:
        create(box, "order_lines", {"order_id": order["id"], "description": description,
                                    "quantity": quantity, "unit_price_cents": price})
        total += quantity * price
    # The totals handler is a reaction (off in this sandbox); stamp what it would.
    status, body = box.call("owner", "PUT", f"/collections/orders/records/{order['id']}",
                            {"subtotal_cents": total, "total_cents": total})
    assert status == 200, body
    return order


def wire_from(box, envelope, signature=None, *, sent_at=None):
    """A delivery built by `box` with its own keys, as its exchange would."""
    with box.active():
        base = str(box.data_dir)
        signature = signature or xbox._sign(base, ex.canonical(envelope))
        wire = xbox._wire(base, envelope, signature)
        if sent_at:
            wire["delivery"]["sent_at"] = sent_at
            wire["delivery_signature"] = xbox._sign(base, ex.delivery_message(wire["delivery"]))
        return wire


def envelope_from(box, recipient, *, doc_id="doc-crafted-1", doc_type="purchase_order", body=None):
    return ex.new_envelope(doc_id=doc_id, doc_type=doc_type, sender=box.domain,
                           recipient=recipient, body=body or {
                               "number": "PO-9", "issue_date": "2026-12-01", "currency": "EUR",
                               "lines": [{"line_id": "1", "description": "Widget", "quantity": "1",
                                          "unit_price_minor": 100, "line_extension_minor": 100}],
                               "totals": {"line_extension_minor": 100, "tax_minor": 0,
                                          "payable_minor": 100}})


def post(network, box, wire):
    status, raw = network.transport("POST", f"https://{box.domain}/webhooks/exchange",
                                    json.dumps(wire).encode(), {"content-type": "application/json"})
    return status, json.loads(raw)


@pytest.fixture
def pair():
    with two_companies(BASE) as (network, buyer, seller):
        yield network, buyer, seller


@pytest.fixture
def connected(pair):
    network, buyer, seller = pair
    connect(buyer, seller)
    return pair


# --- profile and keys ------------------------------------------------------------

def test_profile_is_public_signed_and_carries_no_private_key(pair):
    network, buyer, _ = pair
    status, profile = buyer.call("anon", "GET", "/.well-known/dbbasic")
    assert status == 200
    assert profile["domain"] == "shop.example"
    assert profile["exchange_endpoint"] == "https://shop.example/webhooks/exchange"
    assert profile["document_types"] == list(ex.DOCUMENT_TYPES)
    [key] = profile["keys"]
    assert key["status"] == "active" and key["key_id"] == ex.key_id_for(ex.unb64u(key["public_key"]))
    assert xbox.check_profile(profile, "shop.example") == profile
    pem = next((buyer.data_dir / "exchange" / "private").iterdir()).read_bytes()
    assert b"PRIVATE" not in json.dumps(profile).encode() and pem.decode() not in json.dumps(profile)


def test_profile_is_404_until_the_box_is_named():
    from scripts.try_package import Sandbox
    with Sandbox(["app-exchange"]) as box:
        status, body = box.call("anon", "GET", "/.well-known/dbbasic")
        assert status == 404, body
    with Sandbox(["app-notes"]) as box:
        status, _ = box.call("anon", "GET", "/.well-known/dbbasic")
        assert status == 404, "no package, no profile"


def test_only_an_admin_or_the_owner_manages_partners(pair):
    network, buyer, seller = pair
    status, body = buyer.admin("connect", user="clerk", domain=seller.domain)
    assert status == 403, body
    status, body = buyer.call("clerk", "GET", "/collections/trading_partners/records")
    assert status == 403, body
    status, body = buyer.call("owner", "POST", "/collections/trading_partners/records",
                              {"domain": "x.example", "status": "connected"})
    assert status == 403, "partners are made by the protocol, not typed in"


def test_the_exchange_refuses_without_the_extra_naming_it(pair, monkeypatch):
    network, buyer, _ = pair
    real_import = builtins.__import__

    def no_crypto(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    for name in [n for n in sys.modules if n.startswith("cryptography")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(builtins, "__import__", no_crypto)
    status, body = buyer.call("anon", "GET", "/.well-known/dbbasic")
    assert status == 409 and "dbbasic-object-server[exchange]" in body["error"]
    status, body = buyer.call("anon", "POST", "/webhooks/exchange", {"dron_delivery": "0.1"})
    assert status == 409 and "dbbasic-object-server[exchange]" in body["error"]


# --- connecting ----------------------------------------------------------------------

def test_connecting_is_explicit_and_mutual(pair):
    network, buyer, seller = pair
    status, body = buyer.admin("connect", domain=seller.domain)
    assert status == 200, body
    [asked] = buyer.records("trading_partners")
    [pending] = seller.records("trading_partners")
    assert asked["status"] == "requested" and pending["status"] == "pending"
    assert json.loads(pending["pinned_keys"]) == [], "nothing is trusted before the owner accepts"
    # Before the seller's owner accepts, nothing the buyer sends is accepted.
    status, answer = post(network, seller, wire_from(buyer, envelope_from(buyer, seller.domain)))
    assert status == 403 and answer["code"] == "not_a_partner"
    status, body = seller.admin("accept", partner_id=pending["id"])
    assert status == 200, body
    assert buyer.records("trading_partners")[0]["status"] == "connected"
    assert seller.records("trading_partners")[0]["status"] == "connected"
    # The seller pinned exactly the keys the buyer's domain publishes.
    _, profile = buyer.call("anon", "GET", "/.well-known/dbbasic")
    assert [k["key_id"] for k in json.loads(seller.records("trading_partners")[0]["pinned_keys"])] \
        == [k["key_id"] for k in profile["keys"]]


def test_a_request_signed_with_a_key_the_domain_does_not_publish_cannot_be_accepted(pair):
    """Somebody claiming to be shop.example asks the supplier to connect,
    with their own keys in the profile they carry. The request verifies
    against those keys, so it is stored as pending; accepting it fetches
    shop.example's real profile, finds a different key, and refuses."""
    network, buyer, seller = pair
    from scripts.try_package import Sandbox
    from exchange_harness import Box
    with Sandbox(["app-exchange"]) as evil_sandbox:
        evil = Box(evil_sandbox, "shop.example", "impostor")
        evil.add_user("owner", roles=["owner"])
        assert evil.admin("setup", domain="shop.example", company_name="Not The Shop")[0] == 200
        with evil.active():
            base = str(evil.data_dir)
            env, sig = xbox._signed_envelope(
                base, doc_id="conn-x", doc_type="connection_request", sender="shop.example",
                recipient=seller.domain, body={"profile": xbox.profile(base)})
        status, answer = post(network, seller, wire_from(evil, env, sig))
    assert status == 202, answer
    [pending] = seller.records("trading_partners")
    status, body = seller.admin("accept", partner_id=pending["id"])
    assert status == 409 and body["code"] == "key_mismatch", body
    assert seller.records("trading_partners")[0]["status"] == "pending"


def test_unanswered_requests_are_bounded(pair, monkeypatch):
    network, buyer, seller = pair
    monkeypatch.setattr(xbox, "MAX_PENDING_REQUESTS", 0)
    status, body = buyer.admin("connect", domain=seller.domain)
    assert status == 502 and "429" in body["error"], body


# --- a document crossing -----------------------------------------------------------

def test_a_purchase_order_is_stored_verbatim_and_answered_with_a_verified_receipt(connected):
    network, buyer, seller = connected
    order = purchase_order(buyer)
    status, sent = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 200 and sent["document_type"] == "purchase_order", sent
    [queued] = buyer.records("exchange_outbox")
    assert queued["status"] == "queued"
    result = buyer.deliver()
    assert result["delivered"] == 1, result
    [delivered] = buyer.records("exchange_outbox")
    assert delivered["status"] == "delivered" and delivered["receipt_verified"] == "true"
    [stored] = seller.records("exchange_inbox")
    assert stored["document_id"] == sent["document_id"] and stored["integrity"] == "verified"
    wire = json.loads(stored["raw_body"])
    assert wire["envelope"]["body"]["lines"][0]["unit_price_minor"] == 1850
    assert wire["envelope"]["body"]["totals"]["payable_minor"] == 22200
    # Both sides hold the same receipt, and it verifies against the seller's key.
    receipt = json.loads(delivered["receipt"])
    assert receipt["receipt"] == json.loads(stored["receipt"])["receipt"]
    _, profile = seller.call("anon", "GET", "/.well-known/dbbasic")
    key = {k["key_id"]: k["public_key"] for k in profile["keys"]}[receipt["signature"]["key_id"]]
    assert ex.verify(key, ex.receipt_message(receipt["receipt"]), receipt["signature"])
    # The stored body is the signed document: its signature still verifies.
    _, buyer_profile = buyer.call("anon", "GET", "/.well-known/dbbasic")
    bkey = buyer_profile["keys"][0]["public_key"]
    assert ex.verify(bkey, ex.canonical(wire["envelope"]), wire["signature"])


def test_a_received_document_cannot_be_edited_or_deleted_even_by_an_admin(connected):
    network, buyer, seller = connected
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    buyer.deliver()
    [stored] = seller.records("exchange_inbox")
    status, body = seller.call("admin", "PUT", f"/collections/exchange_inbox/records/{stored['id']}",
                               {"raw_body": "{}"})
    assert status == 409, body
    status, body = seller.call("admin", "DELETE", f"/collections/exchange_inbox/records/{stored['id']}")
    assert status == 409, body


def test_a_resend_stores_nothing_and_gets_the_same_receipt(connected):
    network, buyer, seller = connected
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    buyer.deliver()
    [row] = buyer.records("exchange_outbox")
    stored = json.loads(row["envelope"])
    status, again = post(network, seller, wire_from(buyer, stored["envelope"], stored["signature"]))
    assert status == 200 and again["duplicate"] is True
    assert again["receipt"] == json.loads(row["receipt"])["receipt"]
    assert again["signature"] == json.loads(row["receipt"])["signature"]
    assert len(seller.records("exchange_inbox")) == 1
    assert len(seller.records("orders")) == 1, "one purchase order, one draft sale order"
    assert len(seller.records("order_lines")) == 1


def test_the_same_id_on_a_different_document_is_refused(connected):
    network, buyer, seller = connected
    first = envelope_from(buyer, seller.domain, doc_id="doc-same")
    assert post(network, seller, wire_from(buyer, first))[0] == 200
    second = envelope_from(buyer, seller.domain, doc_id="doc-same",
                           body={**first["body"], "number": "PO-OTHER"})
    status, answer = post(network, seller, wire_from(buyer, second))
    assert status == 409 and answer["code"] == "id_reused"
    assert len(seller.records("exchange_inbox")) == 1


def test_a_forged_signature_is_refused_and_nothing_is_stored(connected):
    network, buyer, seller = connected
    wire = wire_from(buyer, envelope_from(buyer, seller.domain))
    value = wire["signature"]["value"]
    wire["signature"]["value"] = value[:10] + ("A" if value[10] != "A" else "B") + value[11:]
    status, answer = post(network, seller, wire)
    assert status == 401 and answer["code"] == "bad_signature"
    assert seller.records("exchange_inbox") == []


def test_a_tampered_body_is_refused(connected):
    """Somebody between the boxes raises the quantity; the signature was
    over the original bytes."""
    network, buyer, seller = connected
    order = purchase_order(buyer)
    buyer.send("orders", order["id"], partner=seller.domain)

    def tamper(body: bytes) -> bytes:
        wire = json.loads(body)
        if wire.get("envelope", {}).get("type") == "purchase_order":
            wire["envelope"]["body"]["lines"][0]["quantity"] = "1200"
        return json.dumps(wire).encode()

    network.tamper = tamper
    result = buyer.deliver()
    network.tamper = None
    assert result["dead"] == 1, result
    [row] = buyer.records("exchange_outbox")
    assert row["status"] == "dead" and "401" in row["last_error"]
    assert seller.records("exchange_inbox") == []


def test_a_captured_delivery_replayed_later_is_refused(connected):
    network, buyer, seller = connected
    old = ex.utc_stamp(datetime.now(timezone.utc) - timedelta(minutes=30))
    status, answer = post(network, seller,
                          wire_from(buyer, envelope_from(buyer, seller.domain), sent_at=old))
    assert status == 400 and answer["code"] == "stale_delivery"
    assert seller.records("exchange_inbox") == []


def test_a_stranger_is_refused(connected):
    network, buyer, seller = connected
    from scripts.try_package import Sandbox
    from exchange_harness import Box
    with Sandbox(["app-exchange"]) as stranger_sandbox:
        stranger = network.add(Box(stranger_sandbox, "stranger.example", "stranger"))
        stranger.add_user("owner", roles=["owner"])
        assert stranger.admin("setup", domain="stranger.example", company_name="X")[0] == 200
        status, answer = post(network, seller,
                              wire_from(stranger, envelope_from(stranger, seller.domain)))
    assert status == 403 and answer["code"] == "not_a_partner"
    assert seller.records("exchange_inbox") == []


def test_a_disconnected_partner_is_refused_immediately(connected):
    """Even when the notice never reached it: the buyer still thinks it is
    connected and sends, and the seller refuses."""
    network, buyer, seller = connected
    [partner] = seller.records("trading_partners")
    network.down.add(buyer.domain)
    status, body = seller.admin("disconnect", partner_id=partner["id"])
    network.down.discard(buyer.domain)
    assert status == 200 and body["notified"] is False, body
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    result = buyer.deliver()
    assert result["dead"] == 1
    [row] = buyer.records("exchange_outbox")
    assert "403" in row["last_error"] and "not a connected trading partner" in row["last_error"]
    assert seller.records("exchange_inbox") == []


def test_a_document_for_another_box_is_refused(connected):
    network, buyer, seller = connected
    status, answer = post(network, seller,
                          wire_from(buyer, envelope_from(buyer, "elsewhere.example")))
    assert status == 400 and answer["code"] == "wrong_recipient"
    assert seller.records("exchange_inbox") == []


def test_a_type_the_partner_may_not_send_is_refused(connected):
    network, buyer, seller = connected
    [partner] = seller.records("trading_partners")
    status, body = seller.admin("set_types", partner_id=partner["id"],
                                receive_types=["remittance", "invoice"])
    assert status == 200, body
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    buyer.deliver()
    [row] = buyer.records("exchange_outbox")
    # Refused after the seller verified who sent it: a signed refusal, kept.
    assert row["status"] == "refused" and "does not accept purchase_order" in row["last_error"]
    assert seller.records("exchange_inbox") == []


def test_key_rotation_keeps_old_signatures_verifying_and_refuses_an_unvouched_key(connected):
    network, buyer, seller = connected
    buyer.send("orders", purchase_order(buyer, "PO-1")["id"], partner=seller.domain)
    buyer.deliver()
    status, body = buyer.admin("rotate_key")
    assert status == 200, body
    _, profile = buyer.call("anon", "GET", "/.well-known/dbbasic")
    states = {k["key_id"]: k["status"] for k in profile["keys"]}
    assert states == {body["retired"]: "retired", body["active"]: "active"}
    assert not ex.has_private_key(buyer.data_dir, body["retired"])
    # A document signed with the new key is accepted: the old key vouched for it.
    buyer.send("orders", purchase_order(buyer, "PO-2")["id"], partner=seller.domain)
    assert buyer.deliver()["delivered"] == 1
    pinned = {k["key_id"] for k in json.loads(seller.records("trading_partners")[0]["pinned_keys"])}
    assert pinned == {body["retired"], body["active"]}
    # What the old key signed still verifies against the retired key it lists.
    first = [r for r in seller.records("exchange_inbox") if r["key_id"] == body["retired"]][0]
    wire = json.loads(first["raw_body"])
    old_public = [k["public_key"] for k in profile["keys"] if k["key_id"] == body["retired"]][0]
    assert ex.verify(old_public, ex.canonical(wire["envelope"]), wire["signature"])
    # A key nobody pinned vouched for is refused.
    with buyer.active():
        rogue_id, _ = ex.generate_key(buyer.data_dir)
        envelope = envelope_from(buyer, seller.domain, doc_id="doc-rogue")
        rogue_sig = ex.sign(buyer.data_dir, rogue_id, ex.canonical(envelope))
    status, answer = post(network, seller, wire_from(buyer, envelope, rogue_sig))
    assert status == 403 and answer["code"] == "key_not_pinned"


def test_a_partner_that_does_not_answer_is_retried_with_backoff(connected):
    network, buyer, seller = connected
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    network.down.add(seller.domain)
    result = buyer.deliver()
    assert result["retrying"] == 1, result
    [row] = buyer.records("exchange_outbox")
    assert row["status"] == "queued" and row["attempts"] == "1"
    first_retry = ex.parse_stamp(row["next_attempt_at"])
    assert first_retry > datetime.now(timezone.utc) + timedelta(seconds=50)
    assert buyer.deliver()["attempted"] == 0, "not due yet"
    with buyer.active():
        xbox.deliver_due(str(buyer.data_dir), now=first_retry + timedelta(seconds=1))
    [row] = buyer.records("exchange_outbox")
    assert row["attempts"] == "2"
    assert ex.parse_stamp(row["next_attempt_at"]) - first_retry >= timedelta(seconds=119)
    network.down.clear()
    with buyer.active():
        xbox.deliver_due(str(buyer.data_dir), now=datetime.now(timezone.utc) + timedelta(hours=1))
    [row] = buyer.records("exchange_outbox")
    assert row["status"] == "delivered" and len(seller.records("exchange_inbox")) == 1


def test_a_record_is_sent_once_and_only_by_staff_who_may_change_it(connected):
    """Sending commits the business, so it is staff's (admins, the owner
    role, role:manager); and staff send only what they may update."""
    network, buyer, seller = connected
    order = purchase_order(buyer)
    status, body = buyer.send("orders", order["id"], user="clerk", partner=seller.domain)
    assert status == 403, "a plain registered user is a customer, not staff"
    mine = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-C",
                                    "customer_name": "S"}, user="clerk")
    status, body = buyer.send("orders", mine["id"], user="clerk", partner=seller.domain)
    assert status == 403, "not even an order the customer owns"
    assert buyer.records("exchange_outbox") == []
    assert buyer.send("orders", order["id"], partner=seller.domain)[0] == 200
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 409 and body["code"] == "already_sent"


def test_the_requests_went_over_https_to_the_partners_own_domains(connected):
    network, buyer, seller = connected
    buyer.send("orders", purchase_order(buyer)["id"], partner=seller.domain)
    buyer.deliver()
    assert network.requests and all(url.startswith(("https://shop.example/", "https://supplier.example/"))
                                    for _, url in network.requests)
