"""Claim a record before composing the documents that follow from it.

An action shaped "read what has happened to this row, decide what is
still owed, write the documents" is a check-then-write: two submits that
both read before either writes both write. A double click raised two
shipments for one order, two receipts for one pallet, two purchase orders
to one vendor, two refunds for one returned mug, and four return
authorizations for three shipped mugs. The schema `unique` key and a
derived id (action_apply_count) close that when the decision ends in ONE
write; these end in several (a header, its lines, a status), and a
request arriving between the first and the last of them reads a history
that is half written.

So the action claims the row first -- a field set with expected_rev, the
one atomic operation the record layer has (AGENTS.md: "a claim is a
compare-and-set, not a write") -- and reads the history it decides from
only once it holds the claim. Every other request that arrives meanwhile
finds a live claim and is told the row is busy; one that read the row
before the claim landed loses the compare-and-set. The claim is released
when the action ends, whatever happened.

This is the pattern carts.checkout_claim, disputes.resolution_claim and
shipments.label_purchase each wrote by hand, extracted on its fourth and
fifth repetitions (docs/logic-decisions.md #4). Those three keep their
own code: each claim also carries a meaning of its own (the order a cart
is becoming, a label of unknown outcome) that this one deliberately does
not. A claim here means only "somebody is writing from this row".

The value is `<uuid> <utc iso time>`. A claim older than CLAIM_TTL
belongs to a request that died between claiming and releasing (a crash,
a killed worker); it may be taken over, and the history the next request
reads then shows whatever the dead one did write. The field is read_only
in every schema that carries it, so no API client can set or clear one;
the writers here pass preserve_read_only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import object_ids
import object_records

FIELD = "action_claim"
CLAIM_TTL = timedelta(minutes=10)

# How often a compare-and-set is retried when it lost to a write that did
# not claim (a handler restating the order's status, a minted portal
# token). Each retry re-reads the row, so a claim that landed meanwhile is
# seen and answered as busy.
ATTEMPTS = 8


class Busy(Exception):
    """Another request holds the claim (or the row would not stay still
    long enough to claim). `row` is the freshest copy read."""

    def __init__(self, row: dict[str, Any]):
        super().__init__("record is claimed by another request")
        self.row = row


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_live(claim: str, *, now: datetime | None = None) -> bool:
    """True while `claim` may belong to a request that is still running.
    An unreadable stamp is treated as live: assume somebody holds it."""
    claim = str(claim or "").strip()
    if not claim:
        return False
    try:
        stamped = datetime.fromisoformat(claim.split(" ", 1)[1])
    except (IndexError, ValueError):
        return True
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=timezone.utc)
    return (now or _now()) - stamped < CLAIM_TTL


def take(
    collection: str,
    record_id: str,
    *,
    base_dir: Path | str,
    actor: str,
    field: str = FIELD,
) -> tuple[str, dict[str, str]]:
    """Claim `record_id`. Returns (claim, claimed_row).

    Raises Busy when a live claim is held, object_records.RecordNotFoundError
    when the row is gone, and whatever the read or write raised otherwise
    (the caller decides what an unreadable row means for it; here it is
    never "unclaimed").
    """
    row: dict[str, Any] = {}
    for _attempt in range(ATTEMPTS):
        row = object_records.get_collection_record(collection, record_id,
                                                   base_dir=base_dir)
        if is_live(str(row.get(field) or "")):
            raise Busy(row)
        claim = f"{object_ids.new_uuid4()} {_now().isoformat(timespec='seconds')}"
        try:
            claimed = object_records.update_collection_record(
                collection, record_id, {field: claim},
                base_dir=base_dir, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(row))
        except object_records.VersionConflictError:
            continue
        return claim, claimed
    raise Busy(row)


def release(
    collection: str,
    record_id: str,
    claim: str,
    *,
    base_dir: Path | str,
    actor: str,
    field: str = FIELD,
) -> bool:
    """Clear OUR claim, never somebody else's. Returns True when the row no
    longer carries it. Best effort by design: a claim that cannot be
    cleared expires after CLAIM_TTL, which is the recovery for a request
    that died holding one anyway."""
    for _attempt in range(ATTEMPTS):
        try:
            current = object_records.get_collection_record(
                collection, record_id, base_dir=base_dir)
        except object_records.RecordNotFoundError:
            return True
        except Exception:
            return False
        if str(current.get(field) or "").strip() != claim:
            return True
        try:
            object_records.update_collection_record(
                collection, record_id, {field: ""},
                base_dir=base_dir, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(current))
            return True
        except object_records.VersionConflictError:
            continue
        except Exception:
            return False
    return False


def busy_answer(noun: str, record_id: str) -> dict[str, Any]:
    """The 409 a request gets when another one holds the claim."""
    return {"status": 409, "code": "in_progress", "record_id": record_id,
            "error": (f"This {noun} is being worked on by another request "
                      f"right now (a double click, or somebody else at the "
                      f"same screen). Nothing was written by this one; reload "
                      f"it in a moment to see what the other one did.")}
