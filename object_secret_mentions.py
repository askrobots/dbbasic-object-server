"""What the server's entry check reads as one of its own secrets, and a mint
helper that never produces a credential the check would refuse.

object_server refuses, fail closed, any Authorization header that mentions a
device token (ddt_) or a replication key (drk_). A session token or API key
is random URL-safe text, so about one in a million of them begins with one of
those prefixes in some case. Sent back as a bearer credential, it would be
refused on every request and then rate limited. So the minting side re-rolls
until the token is one the check would let through (mint_bearer_token).

This module holds the pattern and nothing else, so both object_server (the
check) and object_identity / object_api_keys (the minting) can import it
without a cycle.
"""

from __future__ import annotations

import re
from typing import Callable

# A bound, not a tuning knob: a re-roll is needed about once in a million
# mints, so needing two in a row is a one-in-a-trillion event and needing
# this many means the random source is broken.
MAX_REROLLS = 16

BOX_SECRET_PREFIXES = ("ddt_", "drk_")


def own_secret_mention_re(prefix: str) -> re.Pattern[str]:
    """Where a header or a bearer token carries one of this box's own
    prefixed secrets (ddt_, drk_), in any case:

      * the prefix at the start, or after any character a token cannot
        hold: a space, ':', '=', ',', but also a quote, a bracket, ';'.
        (It used to be only the first four, so `Bearer "ddt_..."` was read
        as some other bearer token and sent to the identity source.)
      * a WHOLE secret (the prefix and its 32 characters) anywhere at all,
        so `xddt_...` does not carry one out either.

    Not the bare prefix anywhere: sessions and API keys are random
    URL-safe text, where "ddt_" turns up in the middle of about one in
    50,000. Those must keep working, so inside a token only a whole secret
    counts."""
    return re.compile(rf"(?<![A-Za-z0-9_-]){prefix}|{prefix}[a-z2-7]{{32}}", re.IGNORECASE)


_MENTION_RES = tuple(own_secret_mention_re(prefix) for prefix in BOX_SECRET_PREFIXES)


def token_reads_as_own_secret(token: str) -> bool:
    """True when this token, sent as `Authorization: Bearer <token>`, would
    be refused as carrying a device token or replication key. (A bearer
    value follows a space, so the start of the token counts as the start of
    a secret.)"""
    return any(pattern.search(token) for pattern in _MENTION_RES)


def mint_bearer_token(make: Callable[[], str]) -> str:
    """Call `make` until it returns a token the entry check would not refuse.
    Fails loudly after MAX_REROLLS tries rather than looping or handing out a
    credential that can never be used."""
    for _ in range(MAX_REROLLS):
        token = make()
        if not token_reads_as_own_secret(token):
            return token
    raise RuntimeError(
        f"could not mint a bearer token that is not read as a box secret in {MAX_REROLLS} tries")
