"""A minted session token is never one the entry check refuses.

object_server refuses any Authorization header that mentions a device token
(ddt_) or replication key (drk_) prefix, case-insensitively, at the start of
a bearer value. A session token is random URL-safe text, so about one in a
million began with one of them; its owner then got 401 on every request and,
charged to a failure budget, 429. Minting now re-rolls such a token.
"""

from __future__ import annotations

import pytest

import object_api_keys
import object_identity
import object_secret_mentions
import object_server
from test_device_tokens import box, probe, runs  # noqa: F401
from test_object_server import create_identity_session, request

COLLIDING = ["Ddt_lTTWK4JyZAjFNNa7fEI6ri0eYWcox4kF_xb6wSE", "dRk_" + "x" * 39, "DDT_" + "Ab-_" * 10]
CLEAN = "abcdEFGH" + "0123456789" * 3 + "abcde"


@pytest.mark.parametrize("bad", COLLIDING)
def test_a_session_token_that_reads_as_a_box_secret_is_re_rolled(box, monkeypatch, bad):  # noqa: F811
    rolls = iter([bad, CLEAN])
    monkeypatch.setattr(object_identity.secrets, "token_urlsafe", lambda _n: next(rolls))
    token, _ = create_identity_session({"user_id": "u1"})
    monkeypatch.undo()
    assert token == CLEAN
    statuses = [request("/identity", headers=[("authorization", "Bearer " + token)])[0] for _ in range(25)]
    assert statuses == [200] * 25


@pytest.mark.parametrize("bad", ["ddt_" + "a" * 32 + "Q", "Zdrk_" + "b" * 32])
def test_an_api_key_holding_a_whole_box_secret_is_re_rolled_too(monkeypatch, tmp_path, bad):
    # "dbk_" itself keeps an API key from starting with ddt_/drk_; only a whole
    # secret inside the random part could be read as one. Goes through
    # create_api_key so the call site itself is proven wired, not just the helper.
    rolls = iter([bad, CLEAN])
    monkeypatch.setattr(object_api_keys.secrets, "token_urlsafe", lambda _n: next(rolls))
    _meta, token = object_api_keys.create_api_key("u1", "k", base_dir=tmp_path)
    assert token == object_api_keys.TOKEN_PREFIX + CLEAN


def test_minting_fails_loudly_when_the_random_source_never_gives_a_clean_token():
    calls = []

    def always_bad():
        calls.append(1)
        return "ddt_" + "a" * 39

    with pytest.raises(RuntimeError):
        object_secret_mentions.mint_bearer_token(always_bad)
    assert len(calls) == object_secret_mentions.MAX_REROLLS


EDGE_TOKENS = [
    "ddt_" + "a" * 39, "DDT_" + "a" * 39, "Ddt_lTTWK4JyZAjFNNa7fEI6ri0eYWcox4kF_xb6wSE",
    "drk_" + "a" * 39, "DRK_" + "a" * 39, "dRk_" + "Z" * 39,
    "abcddt_" + "Z" * 36,                       # inside, with no whole secret after it
    "abc-ddt_" + "Z" * 35, "ab_drk_" + "Z" * 36,
    "x" + "ddt_" + "a" * 32 + "Q" * 6,             # a whole secret inside
    "xxddt_" + "a" * 32 + "Q",
    "Zddt_" + "Q" * 38, "dbk_ddt_" + "Q" * 35,
    "abcdEFGH" * 5 + "abc", "dd_t" + "a" * 39, "dd" * 20,
]


@pytest.mark.parametrize("token", EDGE_TOKENS)
def test_the_helper_agrees_with_the_entry_check(token):
    header = {"authorization": "Bearer " + token}
    assert object_secret_mentions.token_reads_as_own_secret(token) is object_server._carries_own_secret(header)
