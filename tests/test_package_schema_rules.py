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

