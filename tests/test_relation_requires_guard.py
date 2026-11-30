"""Forgetting `relation.requires` on a pointer a registered user can write is a CI failure.

Every shipped money and stock collection had the same hole until 2026-11-30:
the create rule asked that the new row be the writer's own, and nothing asked
about the row it pointed at, so a refund could be filed on anybody's payment, a
line on anybody's order, a stock move on anybody's product
(tests/test_relation_requires.py, tests/test_relation_requires_collections.py).
The fix is a schema key, and a schema key is exactly the kind of thing the next
collection forgets. So: for every shipped collection some non-admin principal
may create or update under the shipped rules, every relation field either
declares `requires` or is listed in EXEMPT with the reason it needs none.

And because a rollup turns a child into a change to its parent (a refund is
the payment's refunded_cents, a journal line is the journal's balance), a
writable child that a parent rolls up must require `update` on that parent,
not merely `read`.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"

EXEMPT = {
    ("refunds", "invoice_id"): (
        "not the writer's to choose: hook_refunds stamps it from the payment and "
        "LOCKED_CHECK refuses any other value for every writer; payment_id carries "
        "the requirement"),
    ("project_access", "project_id"): (
        "the create rule's own row filter ($owned_projects) is the parent check: "
        "only the project's owner may grant access to it"),
    ("rate_cards", "project_id"): (
        "written only by role:manager, an org-wide role by the shipped rules (it "
        "approves everybody's time and expenses); no rule lets a manager read "
        "projects, so a requirement would refuse the one flow the role exists for"),
    ("rate_cards", "entity_id"): (
        "written only by role:manager (see project_id above)"),
}


def _load(pattern):
    for path in sorted(PACKAGES.glob(pattern)):
        yield path, json.loads(path.read_text())


SCHEMAS = {schema["name"]: (path, schema)
           for path, schema in _load("*/schemas/*.json")
           if isinstance(schema, dict) and schema.get("name")}


def _writable():
    found = set()
    for _path, payload in _load("*/permissions/rules.json"):
        for rule in payload.get("rules", []):
            if rule.get("effect") != "allow" or not rule.get("collection"):
                continue
            if rule.get("principal") == "role:admin":
                continue
            if {"create", "update", "*"} & set(rule.get("actions", [])):
                found.add(rule["collection"])
    return found


WRITABLE = _writable()


def _relations(schema):
    for field in schema.get("fields", []):
        relation = field.get("relation") if isinstance(field, dict) else None
        if isinstance(relation, str):
            yield field["name"], relation, None
        elif isinstance(relation, dict):
            yield field["name"], relation.get("collection"), relation.get("requires")


def test_every_writable_pointer_declares_what_its_writer_must_be_allowed():
    missing = []
    for collection in sorted(WRITABLE & set(SCHEMAS)):
        path, schema = SCHEMAS[collection]
        for name, target, requires in _relations(schema):
            if requires is None and (collection, name) not in EXEMPT:
                missing.append(f"{path.relative_to(ROOT)}: {name} -> {target}")
    assert not missing, (
        "These relations can be written by a non-admin and say nothing about the record "
        "they point at. Add \"requires\": \"update\" (the row moves money, stock or state "
        "of its target) or \"read\" (a reference), or list it in EXEMPT with the reason "
        "(docs/permissions-model.md, 'Pointing at a record you may not act on'):\n"
        + "\n".join(missing))


def test_every_exemption_names_a_real_unchecked_pointer():
    for (collection, name), reason in EXEMPT.items():
        assert reason
        _path, schema = SCHEMAS[collection]
        relations = {field: requires for field, _target, requires in _relations(schema)}
        assert name in relations, f"{collection}.{name} is no longer a relation; drop it from EXEMPT"
        assert relations[name] is None, (
            f"{collection}.{name} now declares requires; drop it from EXEMPT")


def test_a_writable_child_a_parent_rolls_up_requires_update_on_the_parent():
    wrong = []
    for parent, (_path, schema) in SCHEMAS.items():
        for field in schema.get("fields", []):
            rollup = field.get("rollup") if isinstance(field, dict) else None
            if not isinstance(rollup, dict):
                continue
            child, fk = rollup.get("collection"), rollup.get("fk_field")
            if child not in WRITABLE or child not in SCHEMAS:
                continue
            for name, target, requires in _relations(SCHEMAS[child][1]):
                if name == fk and target == parent and requires != "update" \
                        and (child, name) not in EXEMPT:
                    wrong.append(f"{child}.{name} (rolled up by {parent}.{field['name']}): {requires}")
    assert not wrong, wrong
