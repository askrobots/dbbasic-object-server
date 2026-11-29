"""The rules every shipped schema declares for the write lock.

A `unique` or `locked_when` message is what a refused writer reads, and
/flow prints it. fin_journals' was a developer note ("v8: ... checked
inside the write lock -- object_finance.compose_posted_journal ..."),
which tells the person refused nothing they can act on. The history
belongs in the schema's description.
"""

import json
import pathlib
import re

import pytest

PACKAGES = pathlib.Path(__file__).resolve().parents[1] / "packages"


def _rule_messages():
    for path in sorted(PACKAGES.glob("*/schemas/*.json")):
        schema = json.loads(path.read_text())
        for kind in ("unique", "locked_when"):
            rules = schema.get(kind) or []
            for rule in rules if isinstance(rules, list) else [rules]:
                yield f"{path.parent.parent.name}/{path.stem}:{kind}", rule.get("message", "")


# What a developer note looks like: a version tag, a module or function
# name, a field name in parentheses, the lock's own vocabulary.
DEVELOPER_NOTE = re.compile(
    r"^v\d+\b|\bobject_\w+|\w+\.\w+\(|\w+_\w+\.\w+|write lock|provenance marker|"
    r"scan-then-write|generated_from")


@pytest.mark.parametrize("where,message", list(_rule_messages()))
def test_every_rule_message_is_a_sentence_for_the_person_refused(where, message):
    assert message.strip(), f"{where} has no message"
    assert not DEVELOPER_NOTE.search(message), f"{where}: {message}"


# --- seeds ------------------------------------------------------------------------
#
# A package's first install writes its seed file into the fresh collection
# byte for byte: no validation, no unique check (object_packages, the
# seed_writes loop). That is the trusted package-author path, so the place
# to catch a broken seed is here, in CI, not on somebody's first install.
# Every row of every shipped seed is created, in file order, into a fresh
# collection under its schema the way an ordinary write would be: field
# validation, duplicate ids and `unique` keys (within the seed) all refuse.
# `locked_when` binds edits and deletes of an existing row, never a create,
# so a seed cannot break it; a row seeded already in a locked state is
# simply frozen from the start, which is the rule doing its job.

def _schema_for(seed):
    own = seed.parent.parent / "schemas" / f"{seed.stem}.json"
    if own.exists():
        return own
    found = sorted(PACKAGES.glob(f"*/schemas/{seed.stem}.json"))
    return found[0] if found else None


SEEDS = [seed for seed in sorted(PACKAGES.glob("*/seed/*.tsv")) if _schema_for(seed)]


def test_the_seed_check_covers_the_shipped_seeds():
    # site_routes ships no schema anywhere: nothing to validate against.
    assert len(SEEDS) > 50
    with_unique = {seed.stem for seed in SEEDS
                   if json.loads(_schema_for(seed).read_text()).get("unique")}
    assert {"wallets", "wallet_entries", "usage_events"} <= with_unique, with_unique


@pytest.mark.parametrize("seed", SEEDS, ids=lambda s: f"{s.parent.parent.name}/{s.stem}")
def test_every_shipped_seed_row_is_one_the_collection_accepts(seed, tmp_path):
    import csv
    import io

    import object_records

    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / f"{seed.stem}.json").write_text(_schema_for(seed).read_text())
    refused = []
    for row in csv.DictReader(io.StringIO(seed.read_text()), delimiter="\t"):
        try:
            object_records.create_collection_record(
                seed.stem, {k: v for k, v in row.items() if k is not None and v is not None},
                base_dir=tmp_path, actor="test", preserve_read_only=True)
        except Exception as exc:  # noqa: BLE001 -- every refusal is reported
            refused.append(f"{row.get('id')}: {type(exc).__name__}: {exc}")
    assert refused == [], refused
