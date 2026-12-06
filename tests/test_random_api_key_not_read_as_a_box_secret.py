"""A valid API key is never refused because its bytes spell a box secret's prefix.

The entry check reads an Authorization header for a device token (ddt_) or a
replication key (drk_) and refuses, 401 and counted against the client address,
anything that mentions one in a form it cannot credit. It also decoded every
whitespace-separated part as base64, Bearer and Token values included, so about
one random API key in seven million, whose decoded bytes happen to spell
"drk_" or "ddt_", was refused as a failed replication key or device token.
Found when one such key landed on the refused write in
test_dron_write_semantics (CI 3.14t) and left ops/events.jsonl and a
ratelimit/<hash>.txt behind.
"""

from __future__ import annotations

import base64

import pytest

import object_api_keys
import object_server
from scripts.try_package import Sandbox


def _token_body_spelling(prefix: bytes) -> str:
    """The random part of an API key whose base64 decoding contains `prefix`."""
    raw = b"\x01\x02" + prefix + b"\x03\x04" + bytes(range(20))
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize("prefix", [b"drk_", b"ddt_"])
def test_an_api_key_whose_decoded_bytes_spell_a_box_prefix_still_works(tmp_path, monkeypatch, prefix):
    body = _token_body_spelling(prefix)
    monkeypatch.setattr(object_api_keys.secrets, "token_urlsafe", lambda _n: body)
    with Sandbox([], packages_dir=tmp_path / "packages") as box:
        box.add_user("ann")
        header = {"authorization": "Bearer " + box.tokens["ann"]}
        assert prefix.decode() not in box.tokens["ann"].lower()
        assert object_server._authorization_mentions_device_token(header) is False
        assert object_server._authorization_mentions(header, object_server._REPLICATION_KEY_MENTION_RE) is False
        status, _ = box.call("ann", "GET", "/health")
        assert status == 200
        assert not (box.data_dir / "ops" / "events.jsonl").exists()
        assert not (box.data_dir / "ratelimit").exists()


def test_a_basic_credential_is_still_decoded_for_a_device_token():
    secret = "ddt_" + "a" * 32
    header = {"authorization": "Basic " + base64.b64encode(f"host:{secret}".encode()).decode()}
    assert object_server._authorization_mentions_device_token(header) is True
