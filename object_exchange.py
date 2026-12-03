"""object_exchange -- signed business documents between boxes: the primitives.

One company's box sends a purchase order, an invoice or a remittance to
another company's box; the receiver checks who sent it and that nothing in
it changed, stores it verbatim and answers with a signed receipt
(docs/box-to-box-exchange.md). This module is the part of that which has
no opinion about collections: the canonical bytes a signature covers, the
envelope's shape, Ed25519 signing and verification, the box's private key
files, and the transport. object_exchange_box does the reading and writing
of records and calls this.

## Why the crypto is an extra, and how its absence looks

The platform core is dependency-free (pyproject `dependencies = []`), and
Ed25519 is not in the standard library. So `cryptography` is the
`exchange` extra, imported here and nowhere else -- inside the functions
that need it, never at module load, so importing this module (and the
whole server) works on a box without it. A box without it does not stub
the exchange (AGENTS.md "a capability that is absent must refuse"): every
signing or verifying call raises ExchangeUnavailable, whose message names
exactly what to install, and the package objects answer 409 with that
message. tests/test_exchange_core.py pins both the refusal and the rule
that no other module imports `cryptography`.

## The canonical serialisation, exactly

A signature covers bytes, and two boxes must produce the same bytes from
the same document. The canonical form of a JSON value here is:

    json.dumps(value, sort_keys=True, separators=(",", ":"),
               ensure_ascii=False, allow_nan=False).encode("utf-8")

that is: object keys sorted, no whitespace anywhere, strings as UTF-8
(not \\u escapes, except the control characters JSON requires escaping),
and with two refusals that make it unambiguous:

- **No floats, anywhere.** Money is an integer in minor units (AGENTS.md
  #10) and a quantity is a decimal STRING ("1.5"), so a float in a
  document is a mistake, and floats are where two JSON libraries disagree
  about bytes (1e2 vs 100.0). Refused, not converted.
- **Object keys are ASCII.** Python sorts keys by code point and RFC 8785
  (JCS) by UTF-16 code unit; the two orders differ only for keys outside
  the Basic Multilingual Plane. Every key this format defines is ASCII, so
  refusing the rest makes this byte-for-byte JCS for every valid document,
  and a second implementation in another language can use a JCS library.

Values may be any Unicode; integers are written as plain decimal; true,
false and null as themselves.

## Three signed things, kept apart

The same key signs three kinds of message, and each carries its own marker
key so a signature over one can never be presented as another:

- the **envelope** (`dron_document`): the document itself, signed once
  when it is made, kept forever by both sides. Detached: the signature
  sits beside the envelope, not inside it, so what is signed is exactly
  the envelope's canonical bytes.
- the **delivery** (`dron_delivery`): who is sending which envelope (by
  hash) to whom, and when -- signed afresh on every attempt. The receiver
  refuses a delivery stamped outside its clock window, which is what
  stops a captured request from being replayed later, while the document
  itself can be days old (a partner that was down for a day still gets
  the order; the retry is a new delivery of the same envelope).
- the **receipt** (`dron_receipt`): the receiver saying it stored this
  envelope (by hash) at this time. Signed by the receiver; the sender
  verifies it against the receiver's pinned key and keeps it.

A fourth, the **key vouch** (`dron_key_vouch`), is the old key saying the
new key is ours after a rotation; see vouch_message.

## Keys

The box's Ed25519 private keys live under `<data dir>/exchange/private/`,
one file per key (`<hex>.key`, PKCS#8 PEM, unencrypted), the directory
0700 and each file created 0600 with O_EXCL so it is never world-readable
even for an instant. That directory is outside every directory a runtime
backup copies (object_backup.RUNTIME_DATA_DIRS), so no backup holds a
private key; the public halves are records (exchange_keys) and are backed
up. A restored box therefore has its public keys and not its private ones,
and says so (the profile refuses until the key file is put back or the
key rotated) rather than signing with something it does not have. Nothing
here logs, returns or serialises a private key.

A key id is `ed25519:` plus the first 16 hex characters of the SHA-256 of
the raw 32-byte public key: derived, so it cannot be claimed for a
different key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping

DRON_DOCUMENT_VERSION = "0.1"
PROFILE_VERSION = "0.1"

DOCUMENT_TYPES = (
    "purchase_order",
    "order_confirmation",
    "invoice",
    "credit_note",
    "remittance",
    "receipt",
)
# Messages about the relationship itself, never business documents: they
# are not stored in the inbox and not mapped. connection_end says the sender
# ended the relationship (the receiver records the partner disconnected);
# document_refusal says a person at the sender refused a document the
# receiver delivered, naming it by id and envelope hash.
CONTROL_TYPES = ("connection_request", "connection_accept", "connection_end",
                 "document_refusal")

# How a confirmation answers one line of the order (UBL LineStatusCode /
# OrderResponse LineResponse): as asked, changed (quantity, unit or price),
# not supplied (sent with quantity 0), or a line the buyer did not ask for.
LINE_STATUSES = ("accepted", "changed", "rejected", "added")

ALG = "ed25519"
EXTRA_HINT = (
    "Box-to-box exchange needs the `cryptography` package for Ed25519: "
    "install dbbasic-object-server[exchange] (pip install "
    "'dbbasic-object-server[exchange]') and restart the server."
)

KEYS_DIR = "exchange"
PRIVATE_DIR = "private"

# The largest document a box accepts. A purchase order of a few hundred
# lines is tens of kilobytes; anything near this is a mistake or abuse,
# and it is refused before it is parsed.
MAX_DOCUMENT_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
# How far a delivery's stamp may be from our clock, either way.
DEFAULT_CLOCK_WINDOW_SECONDS = 300
CLOCK_WINDOW_ENV = "DBBASIC_EXCHANGE_CLOCK_WINDOW_SECONDS"
TRANSPORT_TIMEOUT_SECONDS = 20

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_UNIT_RE = re.compile(r"^[A-Z0-9]{1,3}$")


# --- units of measure --------------------------------------------------------
#
# Every priced line says what its quantity counts, as a UN/ECE
# Recommendation 20 code (UBL `@unitCode`, EN 16931 BT-130). Phase 0 sent
# every line as C62 ("one"), so ten kilograms and ten bags of coffee arrived
# as the same "10": the receiving box could not tell what it had been sold.
# The codes below are the ones a small trading business meets; a document
# may carry any code of the right shape (Rec 20 has some two thousand, and
# a partner's engine may use one we do not list), but a box only ever MAKES
# one from this table, so what it sends is a code it can name.
#
# Rec 20 revision 3 onwards includes the Rec 21 package codes with an "X"
# prefix (XBG bag, XBX box): a bag of beans is a package, not a measure.
UNIT_NAMES = {
    "C62": "one", "H87": "piece", "EA": "each", "PR": "pair", "SET": "set",
    "DZN": "dozen",
    "KGM": "kilogram", "GRM": "gram", "TNE": "tonne", "LBR": "pound", "ONZ": "ounce",
    "LTR": "litre", "MLT": "millilitre", "GLL": "US gallon",
    "MTR": "metre", "CMT": "centimetre", "MMT": "millimetre", "MTK": "square metre",
    "MTQ": "cubic metre",
    "HUR": "hour", "MIN": "minute", "DAY": "day", "WEE": "week", "MON": "month",
    "ANN": "year",
    "XBG": "bag", "XBX": "box", "XCS": "case", "XBO": "bottle", "XCT": "carton",
    "XPK": "package", "XPA": "packet", "XSA": "sack", "XCR": "crate", "XTN": "tin",
    "XPX": "pallet",
}
# What people type in a product's free-text `unit` ("kg", "Bags", "each").
_UNIT_WORDS = {
    "one": "C62", "unit": "C62", "units": "C62", "count": "C62",
    "piece": "H87", "pieces": "H87", "pc": "H87", "pcs": "H87",
    "each": "EA", "ea": "EA", "item": "EA", "items": "EA",
    "pair": "PR", "pairs": "PR", "set": "SET", "sets": "SET", "dozen": "DZN", "doz": "DZN",
    "kg": "KGM", "kgs": "KGM", "kilo": "KGM", "kilos": "KGM", "kilogram": "KGM",
    "kilograms": "KGM", "kilogramme": "KGM", "kilogrammes": "KGM",
    "g": "GRM", "gr": "GRM", "gram": "GRM", "grams": "GRM", "gramme": "GRM",
    "grammes": "GRM",
    "t": "TNE", "tonne": "TNE", "tonnes": "TNE",
    "lb": "LBR", "lbs": "LBR", "pound": "LBR", "pounds": "LBR",
    "oz": "ONZ", "ounce": "ONZ", "ounces": "ONZ",
    "l": "LTR", "lt": "LTR", "ltr": "LTR", "litre": "LTR", "litres": "LTR", "liter": "LTR",
    "liters": "LTR",
    "ml": "MLT", "millilitre": "MLT", "millilitres": "MLT", "milliliter": "MLT",
    "milliliters": "MLT",
    "gal": "GLL", "gallon": "GLL", "gallons": "GLL",
    "m": "MTR", "metre": "MTR", "metres": "MTR", "meter": "MTR", "meters": "MTR",
    "cm": "CMT", "mm": "MMT", "m2": "MTK", "sqm": "MTK", "m3": "MTQ",
    "h": "HUR", "hr": "HUR", "hrs": "HUR", "hour": "HUR", "hours": "HUR",
    "min": "MIN", "mins": "MIN", "minute": "MIN", "minutes": "MIN",
    "day": "DAY", "days": "DAY", "week": "WEE", "weeks": "WEE",
    "month": "MON", "months": "MON", "year": "ANN", "years": "ANN",
    "bag": "XBG", "bags": "XBG", "box": "XBX", "boxes": "XBX", "case": "XCS",
    "cases": "XCS", "bottle": "XBO", "bottles": "XBO", "carton": "XCT", "cartons": "XCT",
    "package": "XPK", "packages": "XPK", "pack": "XPK", "packs": "XPK",
    "packet": "XPA", "packets": "XPA", "sack": "XSA", "sacks": "XSA",
    "crate": "XCR", "crates": "XCR", "tin": "XTN", "tins": "XTN", "can": "XTN",
    "cans": "XTN", "pallet": "XPX", "pallets": "XPX",
}
DEFAULT_UNIT_CODE = "C62"


def valid_unit_code(value: Any) -> bool:
    """The shape of a Rec 20 code: one to three upper-case letters or digits."""
    return isinstance(value, str) and bool(_UNIT_RE.match(value))


def unit_code_for(text: Any) -> str | None:
    """The Rec 20 code for what somebody typed as a unit ("kg", "Bags",
    "KGM"), or None when it is not one this box can name. Never a guess:
    an unknown unit is a question for a person, because sending "10" of the
    wrong thing is the mistake units exist to prevent."""
    raw = str(text if text is not None else "").strip()
    if not raw:
        return None
    if raw.upper() in UNIT_NAMES:
        return raw.upper()
    return _UNIT_WORDS.get(raw.lower().rstrip("."))


class ExchangeUnavailable(RuntimeError):
    """The `exchange` extra is not installed; the message says what to do."""


class CanonicalError(ValueError):
    """A value that has no canonical form here (a float, a non-ASCII key)."""


class EnvelopeError(ValueError):
    """A document that is not well formed. `problems` lists every reason."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class TransportError(RuntimeError):
    """The partner could not be reached (no answer at all)."""


# --- the optional dependency -------------------------------------------------

def _ed25519():
    """The `cryptography` Ed25519 and serialization modules, or refuse."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:
        raise ExchangeUnavailable(EXTRA_HINT) from exc
    return ed25519, serialization


def available() -> bool:
    try:
        _ed25519()
    except ExchangeUnavailable:
        return False
    return True


# --- canonical bytes -----------------------------------------------------------

def _check_canonicalisable(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        raise CanonicalError(f"{path}: floats have no canonical form here "
                             f"(money is integer minor units, quantities are strings)")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalError(f"{path}: object keys must be strings")
            if not key.isascii():
                raise CanonicalError(f"{path}: object key {key!r} is not ASCII")
            _check_canonicalisable(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_canonicalisable(item, f"{path}[{index}]")
    elif value is None or isinstance(value, (str, int, bool)):
        return
    else:
        raise CanonicalError(f"{path}: {type(value).__name__} is not a JSON value")


def canonical(value: Any) -> bytes:
    """The exact bytes a signature covers (see the module docstring)."""
    _check_canonicalisable(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    text = str(text or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def key_id_for(public_raw: bytes) -> str:
    return "ed25519:" + sha256_hex(public_raw)[:16]


# --- time --------------------------------------------------------------------

def utc_stamp(now: datetime | None = None) -> str:
    """One spelling of an instant: `YYYY-MM-DDTHH:MM:SSZ` (AGENTS.md: two
    spellings of the same instant do not compare equal)."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(text: Any) -> datetime | None:
    text = str(text or "")
    if not _STAMP_RE.match(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def clock_window_seconds() -> int:
    try:
        value = int(os.environ.get(CLOCK_WINDOW_ENV, "") or DEFAULT_CLOCK_WINDOW_SECONDS)
    except ValueError:
        return DEFAULT_CLOCK_WINDOW_SECONDS
    return value if value > 0 else DEFAULT_CLOCK_WINDOW_SECONDS


def within_window(stamp: Any, now: datetime | None = None,
                  window_seconds: int | None = None) -> bool:
    when = parse_stamp(stamp)
    if when is None:
        return False
    now = now or datetime.now(timezone.utc)
    window = timedelta(seconds=window_seconds or clock_window_seconds())
    return abs(now - when) <= window


# --- names -------------------------------------------------------------------

def valid_domain(value: Any) -> bool:
    """A lower-case DNS name with at least one dot: the company's identity.
    IP literals and bare hosts are refused; a box is its domain."""
    text = str(value or "")
    return bool(_DOMAIN_RE.match(text)) and not text.replace(".", "").isdigit()


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def endpoint_for(domain: str) -> str:
    return f"https://{domain}/webhooks/exchange"


def profile_url(domain: str) -> str:
    return f"https://{domain}/.well-known/dbbasic"


def endpoint_on_domain(endpoint: Any, domain: str) -> bool:
    """A partner's endpoint must be https on its own domain: a profile that
    pointed our deliveries somewhere else would make us post documents to
    a host nobody pinned."""
    try:
        parts = urllib.parse.urlsplit(str(endpoint or ""))
    except ValueError:
        return False
    return parts.scheme == "https" and parts.hostname == domain and not parts.username


# --- the envelope ----------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _decimal_string(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        number = Decimal(value)
    except InvalidOperation:
        return False
    return number.is_finite()


def _check_money(body: Mapping[str, Any], key: str, problems: list[str], where: str,
                 required: bool = True) -> None:
    if key not in body:
        if required:
            problems.append(f"{where}.{key} is required")
        return
    if not _is_int(body[key]):
        problems.append(f"{where}.{key} must be an integer in minor units")


def _check_lines(lines: Any, problems: list[str], *, priced: bool, quantity_key: str) -> None:
    if not isinstance(lines, list) or not lines:
        problems.append("body.lines must be a non-empty list")
        return
    seen = set()
    for index, line in enumerate(lines):
        where = f"body.lines[{index}]"
        if not isinstance(line, Mapping):
            problems.append(f"{where} must be an object")
            continue
        line_id = line.get("line_id")
        if not isinstance(line_id, str) or not line_id:
            problems.append(f"{where}.line_id is required")
        elif line_id in seen:
            problems.append(f"{where}.line_id {line_id!r} repeats")
        seen.add(line_id)
        if not isinstance(line.get("description"), str) or not line["description"].strip():
            problems.append(f"{where}.description is required")
        if not _decimal_string(line.get(quantity_key)):
            problems.append(f"{where}.{quantity_key} must be a decimal string")
        if "unit_code" in line and not _UNIT_RE.match(str(line["unit_code"])):
            problems.append(f"{where}.unit_code must be a UN/ECE Rec 20 code")
        if "ref_line_id" in line and not valid_id(line["ref_line_id"]):
            problems.append(f"{where}.ref_line_id must name a line of the document answered")
        if "line_status" in line and line["line_status"] not in LINE_STATUSES:
            problems.append(f"{where}.line_status must be one of {', '.join(LINE_STATUSES)}")
        if priced:
            _check_money(line, "unit_price_minor", problems, where)
            _check_money(line, "line_extension_minor", problems, where)
            if "tax_rate_bps" in line and not _is_int(line["tax_rate_bps"]):
                problems.append(f"{where}.tax_rate_bps must be an integer")


# The same shape, as a JSON Schema another engine can read:
# dron/dron-document.schema.json (tests/test_dron_schema.py holds the two together).
def validate_envelope(envelope: Any) -> None:
    """Raise EnvelopeError listing everything wrong with a document, or
    return None. Pure; it judges shape and types, not whether the sender
    may send it or whether we know the documents it refers to."""
    problems: list[str] = []
    if not isinstance(envelope, Mapping):
        raise EnvelopeError(["the envelope must be a JSON object"])
    if envelope.get("dron_document") != DRON_DOCUMENT_VERSION:
        problems.append(f"dron_document must be {DRON_DOCUMENT_VERSION!r}")
    if not valid_id(envelope.get("id")):
        problems.append("id must be 1-128 characters of A-Z a-z 0-9 . _ : -")
    doc_type = envelope.get("type")
    if doc_type not in DOCUMENT_TYPES + CONTROL_TYPES:
        problems.append(f"type must be one of {', '.join(DOCUMENT_TYPES)}")
    for key in ("sender", "recipient"):
        if not valid_domain(envelope.get(key)):
            problems.append(f"{key} must be a domain name")
    if parse_stamp(envelope.get("created_at")) is None:
        problems.append("created_at must be a UTC time written YYYY-MM-DDTHH:MM:SSZ")
    refs = envelope.get("refs", [])
    if not isinstance(refs, list):
        problems.append("refs must be a list")
    else:
        for index, ref in enumerate(refs):
            if not (isinstance(ref, Mapping) and valid_id(ref.get("id"))
                    and ref.get("type") in DOCUMENT_TYPES):
                problems.append(f"refs[{index}] must be {{id, type}} naming an earlier document")
    body = envelope.get("body")
    if not isinstance(body, Mapping):
        problems.append("body must be an object")
        raise EnvelopeError(problems)
    allowed = {"dron_document", "id", "type", "sender", "recipient", "created_at", "refs", "body"}
    extra = sorted(set(envelope) - allowed)
    if extra:
        problems.append(f"unknown envelope keys: {', '.join(extra)}")

    if doc_type in ("purchase_order", "order_confirmation", "invoice", "credit_note"):
        if not isinstance(body.get("number"), str) or not body["number"].strip():
            problems.append("body.number is required")
        if not _DATE_RE.match(str(body.get("issue_date") or "")):
            problems.append("body.issue_date must be YYYY-MM-DD")
        if not _CURRENCY_RE.match(str(body.get("currency") or "")):
            problems.append("body.currency must be an ISO 4217 code")
        _check_lines(body.get("lines"), problems, priced=True, quantity_key="quantity")
        totals = body.get("totals")
        if not isinstance(totals, Mapping):
            problems.append("body.totals is required")
        else:
            for key in ("line_extension_minor", "tax_minor", "payable_minor"):
                _check_money(totals, key, problems, "body.totals")
        if doc_type == "order_confirmation" and body.get("response") not in (
                "accepted", "rejected", "amended"):
            problems.append("body.response must be accepted, rejected or amended")
        if "due_date" in body and not _DATE_RE.match(str(body["due_date"])):
            problems.append("body.due_date must be YYYY-MM-DD")
    elif doc_type == "remittance":
        if not _CURRENCY_RE.match(str(body.get("currency") or "")):
            problems.append("body.currency must be an ISO 4217 code")
        _check_money(body, "paid_minor", problems, "body")
        if not _DATE_RE.match(str(body.get("paid_on") or "")):
            problems.append("body.paid_on must be YYYY-MM-DD")
        settles = body.get("settles")
        if not isinstance(settles, list) or not settles:
            problems.append("body.settles must list the invoices paid")
        else:
            total = 0
            for index, item in enumerate(settles):
                where = f"body.settles[{index}]"
                if not isinstance(item, Mapping) or not valid_id(item.get("document_id")):
                    problems.append(f"{where}.document_id is required")
                    continue
                _check_money(item, "amount_minor", problems, where)
                if _is_int(item.get("amount_minor")):
                    total += item["amount_minor"]
            if _is_int(body.get("paid_minor")) and total != body["paid_minor"]:
                problems.append("body.paid_minor must equal the sum of body.settles amounts")
    elif doc_type == "connection_end":
        if "reason" in body and not isinstance(body["reason"], str):
            problems.append("body.reason must be text")
    elif doc_type == "document_refusal":
        if not valid_id(body.get("document_id")):
            problems.append("body.document_id must name the refused document")
        if not re.fullmatch(r"[0-9a-f]{64}", str(body.get("envelope_sha256") or "")):
            problems.append("body.envelope_sha256 must be the refused envelope's SHA-256")
        if not isinstance(body.get("reason"), str) or not body["reason"].strip():
            problems.append("body.reason is required")
    elif doc_type == "receipt":
        if not _DATE_RE.match(str(body.get("received_on") or "")):
            problems.append("body.received_on must be YYYY-MM-DD")
        _check_lines(body.get("lines"), problems, priced=False, quantity_key="quantity_received")
    if problems:
        raise EnvelopeError(problems)


def new_envelope(*, doc_id: str, doc_type: str, sender: str, recipient: str,
                 body: Mapping[str, Any], refs: list[Mapping[str, str]] | None = None,
                 created_at: str | None = None) -> dict[str, Any]:
    envelope = {
        "dron_document": DRON_DOCUMENT_VERSION,
        "id": doc_id,
        "type": doc_type,
        "sender": sender,
        "recipient": recipient,
        "created_at": created_at or utc_stamp(),
        "refs": [dict(ref) for ref in (refs or [])],
        "body": dict(body),
    }
    validate_envelope(envelope)
    return envelope


def delivery_message(delivery: Mapping[str, Any]) -> bytes:
    return canonical({"dron_delivery": DRON_DOCUMENT_VERSION, **delivery})


def receipt_message(receipt: Mapping[str, Any]) -> bytes:
    return canonical(receipt)


def vouch_message(key_id: str, public_key: str) -> bytes:
    return canonical({"dron_key_vouch": DRON_DOCUMENT_VERSION,
                      "key_id": key_id, "public_key": public_key})


def profile_message(profile: Mapping[str, Any]) -> bytes:
    return canonical({k: v for k, v in profile.items() if k != "signature"})


# --- keys --------------------------------------------------------------------------

def private_dir(base_dir: Path | str) -> Path:
    return Path(base_dir) / KEYS_DIR / PRIVATE_DIR


def _private_path(base_dir: Path | str, key_id: str) -> Path:
    if not key_id.startswith("ed25519:") or not re.fullmatch(r"[0-9a-f]{16}", key_id[8:]):
        raise ValueError("not a key id")
    return private_dir(base_dir) / f"{key_id[8:]}.key"


def generate_key(base_dir: Path | str) -> tuple[str, str]:
    """Make a new Ed25519 key pair, write the private half 0600 under the
    data dir, and return (key_id, public key base64url). Never returns the
    private half."""
    ed25519, serialization = _ed25519()
    private = ed25519.Ed25519PrivateKey.generate()
    public_raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_id = key_id_for(public_raw)
    folder = private_dir(base_dir)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder.parent, 0o700)
    os.chmod(folder, 0o700)
    pem = private.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    fd = os.open(_private_path(base_dir, key_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, pem)
        os.fsync(fd)
    finally:
        os.close(fd)
    return key_id, b64u(public_raw)


def has_private_key(base_dir: Path | str, key_id: str) -> bool:
    try:
        return _private_path(base_dir, key_id).is_file()
    except ValueError:
        return False


def destroy_private_key(base_dir: Path | str, key_id: str) -> None:
    """A retired key signs nothing more, so its private half is removed:
    what is not kept cannot leak. Its public half stays listed, so what it
    signed still verifies."""
    try:
        _private_path(base_dir, key_id).unlink()
    except (FileNotFoundError, ValueError):
        pass


def sign(base_dir: Path | str, key_id: str, message: bytes) -> dict[str, str]:
    """A detached signature: {alg, key_id, value}."""
    ed25519, serialization = _ed25519()
    path = _private_path(base_dir, key_id)
    try:
        pem = path.read_bytes()
    except FileNotFoundError as exc:
        raise KeyError(f"the private key for {key_id} is not on this box") from exc
    private = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(private, ed25519.Ed25519PrivateKey):
        raise KeyError(f"{key_id} is not an Ed25519 key")
    return {"alg": ALG, "key_id": key_id, "value": b64u(private.sign(message))}


def verify(public_key: str, message: bytes, signature: Any) -> bool:
    """True only for a well-formed Ed25519 signature by this public key over
    exactly these bytes. Anything malformed is False, never an exception
    (except ExchangeUnavailable: no crypto is not "a bad signature")."""
    ed25519, _ = _ed25519()
    if not isinstance(signature, Mapping) or signature.get("alg") != ALG:
        return False
    try:
        raw = unb64u(public_key)
        sig = unb64u(signature.get("value"))
        if len(raw) != 32 or len(sig) != 64:
            return False
        if key_id_for(raw) != signature.get("key_id"):
            return False
        ed25519.Ed25519PublicKey.from_public_bytes(raw).verify(sig, message)
    except Exception as exc:  # InvalidSignature, binascii errors, ValueError
        if isinstance(exc, ExchangeUnavailable):
            raise
        return False
    return True


# --- transport ---------------------------------------------------------------------

Transport = Callable[[str, str, bytes, Mapping[str, str]], "tuple[int, bytes]"]
_transport: Transport | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is refused, not followed: a partner's endpoint is pinned to
    its own domain, and following a 30x would post the document wherever the
    redirect said."""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def urllib_transport(method: str, url: str, body: bytes,
                     headers: Mapping[str, str]) -> tuple[int, bytes]:
    """The production transport: HTTPS with certificate verification
    (urllib's default context), no redirects, a timeout, a size cap."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise TransportError("exchange transport is https only")
    request = urllib.request.Request(url, data=body if method != "GET" else None,
                                     method=method, headers=dict(headers))
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TRANSPORT_TIMEOUT_SECONDS) as response:
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)[:MAX_RESPONSE_BYTES]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(MAX_RESPONSE_BYTES)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TransportError(str(exc)[:200]) from exc


def set_transport(transport: Transport | None) -> None:
    """Replace how requests reach partners (tests deliver in-process
    between two boxes). None restores urllib."""
    global _transport
    _transport = transport


def transport() -> Transport:
    return _transport or urllib_transport


def request_json(method: str, url: str, payload: Any = None) -> tuple[int, Any]:
    """One request through the configured transport; (status, parsed JSON or
    None). TransportError when there was no answer."""
    body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"content-type": "application/json", "accept": "application/json",
               "user-agent": "dbbasic-exchange/" + DRON_DOCUMENT_VERSION}
    status, raw = transport()(method, url, body, headers)
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        return status, None
