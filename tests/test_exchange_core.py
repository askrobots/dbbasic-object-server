"""The exchange primitives: canonical bytes, Ed25519 keys, envelopes, refusal.

Everything a second implementation would have to agree with byte for byte
(the canonical form), everything that keeps the private key private (file
modes, backups), and the rule that the optional `cryptography` dependency
is imported in one module only and refuses clearly when it is missing.
"""

from __future__ import annotations

import builtins
import os
import re
import stat
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_backup
import object_exchange as ex

REPO = Path(__file__).resolve().parent.parent

# Tests that generate or use a key need the `exchange` extra; without it they
# skip (a `.[test]` install), while the refusal and import-rule tests below
# run either way.
needs_extra = pytest.mark.skipif(not ex.available(),
                                 reason="needs the exchange extra: pip install -e '.[exchange]'")


# --- canonical bytes ------------------------------------------------------------

def test_canonical_form_is_sorted_keys_no_whitespace_utf8():
    """The signature covers these bytes; a second engine must produce the
    same ones, so the rule is pinned to a literal."""
    value = {"b": 1, "a": {"z": "café", "y": [True, None, -3]}}
    assert ex.canonical(value) == '{"a":{"y":[true,null,-3],"z":"café"},"b":1}'.encode("utf-8")


def test_canonical_form_refuses_floats_and_non_ascii_keys():
    """A float is where two JSON libraries disagree about bytes, and money is
    never one; a non-ASCII key is where code-point and JCS ordering differ."""
    with pytest.raises(ex.CanonicalError):
        ex.canonical({"amount": 18.5})
    with pytest.raises(ex.CanonicalError):
        ex.canonical({"lines": [{"q": 1.0}]})
    with pytest.raises(ex.CanonicalError):
        ex.canonical({"clé": 1})


# --- keys ----------------------------------------------------------------------

@needs_extra
def test_private_key_file_is_0600_in_a_0700_directory_and_id_is_derived(tmp_path):
    key_id, public = ex.generate_key(tmp_path)
    path = tmp_path / "exchange" / "private" / f"{key_id[8:]}.key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
    assert key_id == ex.key_id_for(ex.unb64u(public))
    # The returned public half is not the private key, and nothing else is returned.
    assert public.encode() not in path.read_bytes()


@needs_extra
def test_signature_verifies_and_any_change_breaks_it(tmp_path):
    key_id, public = ex.generate_key(tmp_path)
    message = ex.canonical({"x": 1})
    sig = ex.sign(tmp_path, key_id, message)
    assert ex.verify(public, message, sig)
    assert not ex.verify(public, ex.canonical({"x": 2}), sig)
    other_id, other_public = ex.generate_key(tmp_path)
    assert not ex.verify(other_public, message, sig), "a signature names its key"
    flipped = ("B" if sig["value"][0] == "A" else "A") + sig["value"][1:]
    assert not ex.verify(public, message, {**sig, "value": flipped})
    assert not ex.verify(public, message, {**sig, "alg": "rsa"})
    assert not ex.verify(public, message, "garbage")


@needs_extra
def test_a_destroyed_private_key_signs_nothing(tmp_path):
    key_id, _ = ex.generate_key(tmp_path)
    ex.destroy_private_key(tmp_path, key_id)
    assert not ex.has_private_key(tmp_path, key_id)
    with pytest.raises(KeyError):
        ex.sign(tmp_path, key_id, b"x")


@needs_extra
def test_no_backup_carries_a_private_key(tmp_path):
    """The private key is the most sensitive thing on the box; a runtime
    backup is copied off-box. The exchange directory is outside every
    directory a backup takes, and this proves it on a real archive."""
    data = tmp_path / "data"
    objects = tmp_path / "objects"
    (data / "collections").mkdir(parents=True)
    (data / "collections" / "x.tsv").write_text("id\n1\n")
    objects.mkdir()
    key_id, _ = ex.generate_key(data)
    pem = (data / "exchange" / "private" / f"{key_id[8:]}.key").read_bytes()
    out = tmp_path / "backup.tar.gz"
    object_backup.create_runtime_backup(out, objects_dir=objects, data_dir=data)
    with tarfile.open(out) as archive:
        names = archive.getnames()
        blobs = b"".join(archive.extractfile(m).read() for m in archive.getmembers() if m.isfile())
    assert not any("exchange" in name for name in names), names
    assert pem not in blobs and b"PRIVATE KEY" not in blobs


# --- the optional dependency -------------------------------------------------------

def test_missing_cryptography_refuses_naming_the_extra(monkeypatch, tmp_path):
    """No stub: a box without the extra cannot sign or verify, and the
    refusal says exactly what to install."""
    real_import = builtins.__import__

    def no_crypto(name, *args, **kwargs):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("No module named 'cryptography'")
        return real_import(name, *args, **kwargs)

    for name in [n for n in sys.modules if n == "cryptography" or n.startswith("cryptography.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(builtins, "__import__", no_crypto)
    assert ex.available() is False
    with pytest.raises(ex.ExchangeUnavailable, match=r"dbbasic-object-server\[exchange\]"):
        ex.generate_key(tmp_path)
    with pytest.raises(ex.ExchangeUnavailable):
        ex.verify("AAAA", b"x", {"alg": "ed25519", "key_id": "k", "value": "v"})
    # The pure parts still work: the module itself imports nothing optional.
    assert ex.canonical({"a": 1}) == b'{"a":1}'


def test_only_the_exchange_module_imports_cryptography():
    """The core stays dependency-free: one module may import the extra, and
    only inside functions."""
    pattern = re.compile(r"^\s*(from\s+cryptography|import\s+cryptography)", re.M)
    offenders = []
    for path in list(REPO.glob("*.py")) + list((REPO / "packages").rglob("*.py")) \
            + list((REPO / "scripts").rglob("*.py")):
        if path.name == "object_exchange.py":
            continue
        if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == []
    source = (REPO / "object_exchange.py").read_text()
    top_level = [line for line in source.splitlines()
                 if re.match(r"^(from|import)\s+cryptography", line)]
    assert top_level == [], "imported at module level"


def test_pyproject_keeps_core_dependencies_empty_and_offers_the_extra():
    text = (REPO / "pyproject.toml").read_text()
    assert re.search(r"^dependencies = \[\]$", text, re.M)
    assert re.search(r'^exchange = \[\s*"cryptography>=42",?\s*\]', text, re.M)


# --- envelopes -----------------------------------------------------------------------

def _po(**overrides):
    body = {
        "number": "PO-1042", "issue_date": "2026-12-01", "currency": "EUR",
        "lines": [{"line_id": "1", "description": "Widget", "quantity": "12",
                   "unit_code": "H87", "unit_price_minor": 1850,
                   "line_extension_minor": 22200}],
        "totals": {"line_extension_minor": 22200, "tax_minor": 0, "payable_minor": 22200},
    }
    body.update(overrides)
    return body


def test_a_well_formed_purchase_order_passes_and_money_must_be_integers():
    env = ex.new_envelope(doc_id="doc-1", doc_type="purchase_order", sender="shop.example",
                          recipient="supplier.example", body=_po())
    assert env["dron_document"] == "0.1" and env["refs"] == []
    bad = dict(env, body=_po(totals={"line_extension_minor": "22200", "tax_minor": 0,
                                     "payable_minor": 22200}))
    with pytest.raises(ex.EnvelopeError, match="integer in minor units"):
        ex.validate_envelope(bad)
    with pytest.raises(ex.EnvelopeError, match="ISO 4217"):
        ex.validate_envelope(dict(env, body=_po(currency="euro")))
    with pytest.raises(ex.EnvelopeError, match="decimal string"):
        ex.validate_envelope(dict(env, body=_po(lines=[{**_po()["lines"][0], "quantity": 12}])))


def test_every_problem_is_listed_at_once():
    with pytest.raises(ex.EnvelopeError) as info:
        ex.validate_envelope({"dron_document": "0.1", "id": "", "type": "nonsense",
                              "sender": "x", "recipient": "y.example", "created_at": "today",
                              "body": {}, "extra": 1})
    assert len(info.value.problems) >= 5


def test_a_remittance_must_add_up():
    body = {"currency": "EUR", "paid_minor": 100, "paid_on": "2026-12-05",
            "settles": [{"document_id": "inv-1", "amount_minor": 60}]}
    with pytest.raises(ex.EnvelopeError, match="sum"):
        ex.new_envelope(doc_id="r1", doc_type="remittance", sender="a.example",
                        recipient="b.example", body=body)


def test_clock_window_and_one_spelling_of_time():
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    assert ex.utc_stamp(now) == "2026-12-01T12:00:00Z"
    assert ex.within_window("2026-12-01T12:04:00Z", now)
    assert not ex.within_window(ex.utc_stamp(now - timedelta(minutes=6)), now)
    assert not ex.within_window("2026-12-01T12:00:00+00:00", now), "one spelling only"


def test_domains_and_endpoints():
    assert ex.valid_domain("supplier.example")
    for bad in ("Supplier.example", "localhost", "10.0.0.1", "a..b", "-a.example"):
        assert not ex.valid_domain(bad), bad
    assert ex.endpoint_on_domain("https://s.example/webhooks/exchange", "s.example")
    assert not ex.endpoint_on_domain("http://s.example/webhooks/exchange", "s.example")
    assert not ex.endpoint_on_domain("https://evil.example/x", "s.example")
    assert not ex.endpoint_on_domain("https://s.example@evil.example/x", "s.example")


def test_production_transport_is_https_only_and_never_reached_here(monkeypatch):
    with pytest.raises(ex.TransportError, match="https only"):
        ex.urllib_transport("POST", "http://s.example/webhooks/exchange", b"{}", {})
    assert ex.transport() is ex.urllib_transport
    seen = []
    ex.set_transport(lambda *a: seen.append(a) or (200, b'{"ok": true}'))
    try:
        assert ex.request_json("GET", "https://s.example/x") == (200, {"ok": True})
    finally:
        ex.set_transport(None)
    assert seen and ex.transport() is ex.urllib_transport
