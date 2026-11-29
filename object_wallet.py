"""Append a debit to a wallet, claiming the balance it was decided from.

A wallet's balance IS its entries (docs/logic-decisions.md: balances are
derived, never stored), and the only atomic operation the record layer
offers is a single write. So "this wallet can afford it" holds under a
race only when the debit itself names what it read: wallet_entries v3
declares (wallet_id, spend_seq) unique, and a debit carries one more than
the highest spend_seq among the rows its writer summed. Two debits that
read the same rows propose the same number, the write lock lets one in,
and the other re-reads -- now seeing the first -- and decides again.

hook_wallet_entries is the authority on whether a debit fits, but it runs
before the write lock (AGENTS.md: "hooks cannot close a race"), and a
trusted server-side write does not run it at all. So callers that must be
gated pass the hook in as `gate`, asked again on every attempt against the
rows that attempt read; the spend_seq claim is what makes the gate's yes
still true at the moment of the write.

Checkout's gift-card spend was the first writer to claim. The template
runner's hold, its settlement charge and action_resolve_run's charge did
not, and four overlapping runs held four times against a wallet with room
for two. Every debit writer now comes through here (doctrine #4: the
pattern repeated). Credits never claim: giving money back cannot overdraw
anything, and a credit with a blank spend_seq is exempt from the key.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import object_records

ENTRIES = "wallet_entries"

# A lost claim means another debit landed between this writer's read and
# its write; each retry re-reads. Twenty is the number checkout used.
ATTEMPTS = 20


class Unreadable(Exception):
    """The wallet's entries cannot be read, so its balance is unknown."""


class Refused(Exception):
    """`compose` or `gate` said no. `message` is the reason, verbatim."""

    def __init__(self, message: str, *, status: int = 402):
        super().__init__(message)
        self.message = message
        self.status = status


class AlreadyWritten(Exception):
    """An entry with this generated_from is already on the ledger: the debit
    was written before (a retry, a replay, a second settler)."""

    def __init__(self, existing_id: str):
        super().__init__(f"already written as wallet_entries/{existing_id}")
        self.existing_id = existing_id


class Contended(Exception):
    """The balance kept moving under this writer for ATTEMPTS reads."""


def _int(value: Any) -> int:
    try:
        return int(str(value or "0").strip() or "0")
    except ValueError:
        return 0


def entries_of(wallet_id: str, *, base_dir: Path | str) -> list[dict[str, str]]:
    """This wallet's entries, strictly: an unreadable ledger is not an empty
    one, and a balance summed from nothing would authorise anything."""
    try:
        rows = object_records.read_collection_records(ENTRIES, base_dir=base_dir)
    except Exception as exc:
        raise Unreadable(str(exc)[:160]) from exc
    return [row for row in rows if str(row.get("wallet_id") or "").strip() == wallet_id]


def balance_of(rows) -> int:
    return sum(_int(row.get("amount_minor")) for row in rows)


def next_spend_seq(rows) -> int:
    return 1 + max((_int(row.get("spend_seq")) for row in rows), default=0)


def append_debit(
    wallet_id: str,
    compose: dict[str, Any] | Callable[[list[dict[str, str]]], dict[str, Any]],
    *,
    base_dir: Path | str,
    actor: str,
    gate: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, str]:
    """Write one debit against `wallet_id` and return the stored row.

    `compose` is the entry (amount_minor negative), or a function of the
    wallet's current rows that returns it -- for a writer whose amount
    depends on the balance (checkout applies what is left on a card) --
    and may raise Refused. `gate(entry)` returns "" to allow or the
    refusal's words. Both are asked again after every lost claim.

    Raises Unreadable, Refused, AlreadyWritten (the entry's generated_from
    is already on the ledger), Contended, or whatever the write raised.
    """
    for _attempt in range(ATTEMPTS):
        rows = entries_of(wallet_id, base_dir=base_dir)
        entry = dict(compose(rows) if callable(compose) else compose)
        entry["wallet_id"] = wallet_id
        entry["spend_seq"] = str(next_spend_seq(rows))
        if gate is not None:
            refusal = gate(entry)
            if refusal:
                raise Refused(refusal)
        try:
            # preserve_read_only: spend_seq is read_only, so no API client
            # can write one; the trusted writers here are the ones that claim.
            return object_records.create_collection_record(
                ENTRIES, entry, base_dir=base_dir, actor=actor,
                preserve_read_only=True)
        except object_records.UniqueConstraintError as exc:
            if "spend_seq" in exc.fields:
                continue                 # another debit landed first: re-read
            raise AlreadyWritten(exc.existing_id) from exc
    raise Contended(f"wallet {wallet_id} kept changing for {ATTEMPTS} reads")


def write_each_once(entries, *, base_dir: Path | str, actor: str) -> int:
    """Write a settlement's entries in the order given, each at most once:
    debits through append_debit (claimed, ungated -- they spend money a
    hold already reserved), credits through append_once. An entry whose
    generated_from is already on the ledger is skipped, so a settlement
    that died part-way is finished by running it again. Returns how many
    entries this call wrote."""
    written = 0
    for entry in entries:
        if _int(entry.get("amount_minor")) < 0:
            try:
                append_debit(str(entry.get("wallet_id") or "").strip(), entry,
                             base_dir=base_dir, actor=actor)
            except AlreadyWritten:
                continue
            written += 1
        elif append_once(entry, base_dir=base_dir, actor=actor):
            written += 1
    return written


def append_once(entry: dict[str, Any], *, base_dir: Path | str, actor: str) -> bool:
    """Write a CREDIT (a release, a reversal) that carries a generated_from,
    once. Returns False when that marker is already on the ledger -- the
    replay, retry or second settler the unique key exists to stop."""
    try:
        object_records.create_collection_record(ENTRIES, entry, base_dir=base_dir,
                                                actor=actor)
    except object_records.UniqueConstraintError as exc:
        if "generated_from" in exc.fields:
            return False
        raise
    return True
