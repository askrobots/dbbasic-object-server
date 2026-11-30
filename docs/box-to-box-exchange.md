# Box-to-box exchange of business documents (proposal)

**Status: PROPOSAL. Nothing in this document is built.** There is no
`/.well-known/dbbasic` profile, no trading-partner collection, no inbox, no
signed envelope and no exchange code in this repository today. Every
"will", "would" and "is" below describes the intended design, not behaviour
you can use. The mechanisms it says it would reuse (the email outbox, the
daemon, `unique`, `locked_when`, `locked_checks`, relations with `requires`,
the permission engine, the change log) do exist and are linked where they are
named; the exchange built from them does not. The names in the examples
(collections, fields, paths) are illustrative and will change.

## Why

A simulation of two companies, a shop buying from a supplier, each on its own
box, closed the whole purchase cycle with both books agreeing. But every step
that crossed from one company to the other was retyped by hand: the supplier
keyed in the shop's order, the shop keyed in the supplier's invoice, each side
keyed in the payment. The two boxes shared no identifiers, so nothing could say
that the shop's purchase order 1042 and the supplier's sales order SO-77 were
the same order. Agreement at the end was reached by people, not by the boxes.

The goal is that one company's box can send a business document to another
company's box, the receiving box can check who sent it and that it was not
altered, and the document becomes the right local record with both sides
holding the same identifiers and the same evidence.

## Options considered

None of these is rejected outright; each is not enough on its own.

- **Email only.** Everyone has it and the outbox already sends it. But a PDF in
  an inbox is for a human to read and retype; there is no identity beyond a
  forgeable From line, no receipt, no idempotency, no structure. It stays as
  the fallback (phase 3), not the base.
- **Each box calls the other's record API with keys.** Works for two boxes you
  run both of. It makes every company hand out write credentials into its own
  books, tied to its own schema, and the other side must know your collection
  names. A partner should be able to deliver a document, not edit records.
- **A central hub.** One place that routes and stores everyone's documents is
  simple to reason about and is exactly the dependency, cost and single point
  of failure a self-hosted box exists to avoid.
- **EDI (X12 or EDIFACT over AS2).** The established answer, with signed
  documents and signed receipts (MDNs). We borrow the ideas (signed receipt,
  store-and-forward, document types in a fixed order). We do not adopt the
  formats or the toolchain: they are expensive to implement and unfriendly to
  small companies.
- **Peppol (UBL, EN 16931, through access points).** The right interoperability
  target for invoices across companies on other software and for public-sector
  buyers. It needs a registered access point and network membership, so it is
  a later bridge. Field meanings in our envelope follow UBL and EN 16931 so the
  bridge is a mapping, not a redesign.
- **ActivityPub-style federation.** We borrow the shape: an actor with an
  inbox, delivery by signed HTTP POST, and the actor's key published at a known
  URL. We do not borrow social semantics or open-world delivery; trading
  partners here are an explicit, mutual allow list.
- **Blockchain.** Not needed. What it would give this case is authorship, tamper
  evidence and a shared record, and signed documents plus a hash-chained change
  log (see "Proof and reconciliation") provide them between two parties without
  a ledger nobody asked to run.

## The design

### 1. Identity: the domain is the company

A box is identified by the domain it is served from. It publishes a signed
profile at `/.well-known/dbbasic`:

- box id (stable, so a domain change does not orphan history)
- legal name, country, tax ids
- inbox URL
- Ed25519 public key, plus the previous public key for rotation
- accepted document types
- the DRON document version it speaks (see [dron.md](dron.md))

The profile is signed by the key it carries, so a copy fetched later can be
checked against the pinned fingerprint (below). Trust comes from the partner
relationship, not from the profile alone.

### 2. Trading partners: explicit, mutual, revocable

Documents are accepted only from a partner. A relationship is made by:

1. one owner sends a connection request naming their box;
2. the other box's owner accepts it;
3. each side pins the other's key fingerprint at that moment;
4. each side records, per direction, which document types are allowed;
5. each side links the partner to a local contact or entity record, so a
   received order lands under a known customer.

Either side can revoke at any time; once revoked, every later document is
refused. A key change by a partner is accepted only through the rotation
fields in the profile (new key vouched for by the pinned one); otherwise the
partner is suspended until an owner re-confirms.

### 3. The document envelope

Every document is one DRON document: JSON, versioned, signed. A short and
**illustrative** example:

```json
{
  "dron_document": "0.1",
  "id": "doc_01J9ZK3Q7V8M2N4P5R6S",
  "type": "order",
  "issued_at": "2026-12-01T09:30:00Z",
  "from": "shop.example",
  "to": "supplier.example",
  "refs": {"buyer_number": "PO-1042", "in_reply_to": null},
  "body": {
    "currency": "EUR",
    "lines": [
      {"seller_sku": "WID-10", "buyer_sku": "A-553", "gtin": "04012345678901",
       "quantity": 12, "unit": "H87", "unit_price": 1850}
    ]
  },
  "sha256": "<hash of the canonical body>",
  "signature": "<Ed25519 signature over the canonical document>"
}
```

Rules:

- `id` is globally unique and is what makes delivery idempotent.
- `refs` carries `in_reply_to` (the id of the document this answers) and each
  side's own number (`buyer_number`, `seller_number`), so both sides can find
  the record on their own side.
- Money is an integer in minor units with an ISO 4217 currency code
  (`1850` is 18.50 EUR). Quantities use UN/ECE unit codes (`H87` is "piece").
  Lines can carry the seller's SKU, the buyer's SKU and a GTIN.
- Field meanings follow UBL and EN 16931 wherever an equivalent exists.
- `sha256` and `signature` are over a canonical serialisation of the document.

Document types, in the order they would be built:
`order`, `order_response`, `despatch_advice`, `invoice`, `credit_note`,
`remittance`, `statement`.

### 4. Transport

- **Push over HTTPS**, signed with HTTP Message Signatures (RFC 9421), to the
  partner's inbox URL.
- **A signed receipt** returns from the receiving box once the document is
  stored (in the spirit of an AS2 MDN). The sender records it against the
  document. A receipt means "stored and passed the checks", not "accepted by
  the business".
- **Store-and-forward.** Sending is a record in an outgoing collection, drained
  by the daemon with retries and backoff, the way the existing email outbox is
  (see [write-pipeline.md](write-pipeline.md#the-asynchronous-tail-the-daemon-seconds-later)
  and the `email_outbox` collection in [app-packages.md](app-packages.md)). A
  partner that is down for a day costs a delay, not a lost order.
- **Idempotency.** The receiver's inbox declares the document `id` `unique`
  ([validation-and-logic.md](validation-and-logic.md#uniqueness--declared-in-the-schema-enforced-inside-the-write-lock)),
  so a retry of something already stored is recognised and answered with the
  same receipt.
- **Pull for large documents.** The envelope carries a URL and hash; the
  receiver fetches the body.
- **Email fallback**: a human-readable PDF with the signed JSON attached
  (the hybrid idea of Factur-X), for partners with no reachable box.

### 5. Inbound handling

A received document passes checks first, in order: the sender is an active
partner, the signature verifies against the pinned key, the type is allowed in
that direction, and size and rate limits hold. Only then is it written,
verbatim, to an `inbox_documents` collection that is append-only and frozen
with `locked_when`
([validation-and-logic.md](validation-and-logic.md#locked-when-settled--declared-in-the-schema-enforced-inside-the-write-lock)),
so what arrived cannot be edited afterwards by anyone.

Turning the document into local records is declared by packages, not coded per
partner. For example, `app-orders` would declare that it receives `order` and
creates a sales order, and a future supplier-bills package would declare that
it receives `invoice` and creates a bill. The mapping runs as a narrow partner
principal under the normal permission engine
([permissions-model.md](permissions-model.md)), which can create the mapped
records and nothing else. Relations the mapping writes carry `requires` like
any other writer's
([permissions-model.md](permissions-model.md#pointing-at-a-record-you-may-not-act-on)).

Two firm rules:

- **Invoices are never paid automatically.** A received invoice becomes a bill
  waiting for a person.
- **Three-way match.** A bill is checked against the purchase order and the
  receipt (or despatch advice) before it can be approved; a mismatch is shown,
  not corrected silently. A decision across collections like this is the job of
  `locked_checks`
  ([validation-and-logic.md](validation-and-logic.md#locked-checks--a-decision-across-collections-made-inside-the-write-lock)).

### 6. Proof and reconciliation

Both sides keep the signed original and every receipt. Each document's hash is
also recorded in the change log; the log becomes tamper-evident once it is
hash-chained, which does not exist yet and is a dependency of that claim, not
something this proposal provides. Periodically a `statement` document lists a
side's open items by document id, so the other side compares ids rather than
re-reading PDFs; differences are listed, not auto-fixed.

### 7. Payments

Money never moves between boxes. A `remittance` document tells the payee that a
payment was made: amount, currency, the invoice ids it settles and a structured
reference (an ISO 11649 `RF` creditor reference) that the payee's bank import
can match to the invoice. The bank statement stays the proof of payment.

## Security summary

- Authenticity: Ed25519 signatures on documents and on HTTP requests; keys
  pinned per partner; rotation only through the pinned key.
- Authorisation: explicit mutual partner list, per-direction document types,
  revocable at any time; a partner principal that can only create mapped
  records.
- Integrity: sha256 and signature; inbox rows frozen by `locked_when`; hashes in
  the change log.
- Replay and duplication: globally unique `id` enforced by `unique`.
- Abuse: size and rate limits before storage; unknown senders refused before
  any parsing beyond the headers.
- Money: no automatic payment, ever; three-way match before a bill is approved.
- Secrets: the private signing key is the most sensitive item on the box; how
  it is held is an open decision below.

## Why it fits dbbasic

Most of it is declarations over mechanisms that exist: the outbox and daemon
for delivery, `unique` for idempotency, `locked_when` for an immutable inbox,
`locked_checks` for cross-record decisions, relations with `requires` and the
permission engine for what a partner may touch, the change log for evidence.
Exchange itself would be declared in packages (which document type creates
which record), in the style of [dron.md](dron.md), rather than written as
per-partner code. And it is peer to peer: no hub, no shared database, each
company keeps its own box.

## Phased plan

- **Phase 0.** Identity profile, trading partners, inbox, signed `order` and
  `invoice`. Measured by rerunning the two-company simulation with **zero
  retyped steps** across the boundary.
- **Phase 1.** `order_response`, `despatch_advice`, `remittance`; a supplier
  bills package; sales order to invoice and purchase order to bill linking.
- **Phase 2.** `statement`, `credit_note`.
- **Phase 3.** Email fallback, Peppol bridge, an opt-in directory.

## Open decisions for the owner

1. **JSON envelope or UBL XML from day one.** JSON is far simpler to build and
   test now; UBL XML removes a later mapping for the Peppol bridge.
2. **Key storage and protection.** Where the Ed25519 private key lives
   (see [secrets-and-credentials.md](secrets-and-credentials.md)), who can
   rotate it, and what happens if it leaks.
3. **What is automatic per partner.** Proposed default: orders opt-in per
   partner, invoices never automatic.
4. **An opt-in directory** so companies can find each other's boxes, versus
   exchanging profiles by hand.
5. **When to build the Peppol bridge**, given it needs an access point and
   membership.
