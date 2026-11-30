"""Every shipped pointer that declares `relation.requires`, probed over HTTP.

The refund hole (tests/test_relation_requires.py) was one instance of a shape
every owner-scoped package shipped: "registered users create rows whose
owner_id is their own", with nothing asking about the row the new one points
at. A line on somebody's order, a stock move on somebody's product, a journal
line in somebody's books, a message in somebody's thread, a dispute (and so a
refund or a credit) about somebody's payment -- each child was the writer's and
acted on a parent that was not.

For each collection, through the real ASGI app with enforcement on, as a
registered non-admin who owns nothing involved: mallory writes a complete,
otherwise valid row of her own pointing at a parent ann owns, and is refused by
the check (400 exactly like a missing record when she cannot see the parent,
403 naming the field when she can see it but may not act on it). The same
write by ann, pointing at her own parent, is not refused by the check. Where
the shipped rules let a registered user update the row, re-pointing her own
row at ann's parent is refused too.

A target every registered user may read (a public forum topic, a shared
denomination) with `requires: read` is where the check is meant to let mallory
through; those cases assert exactly that.

Rows are synthesized from each schema (required fields filled by type; parents
written in-process, owned by whoever needs them) so a field added to a schema
does not need this file edited. OVERRIDES holds what a type cannot guess.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_field_permissions
import object_ids
import object_permissions
import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"

# Values a field's type cannot supply: money with a ceiling, a quantity a gate
# measures, a state a hook insists on at create.
OVERRIDES = {
    "invoices": {"total_cents": "1000000", "status": "sent"},
    "orders": {"status": "confirmed"},
    "payments": {"amount_cents": "100"},
    "supplier_payments": {"currency": "EUR"},
    "disputes": {"status": "open"},
    "return_authorizations": {"status": "requested"},
    "time_logs": {"status": "draft"},
    "expenses": {"status": "draft"},
    "fin_journals": {"status": "draft"},
    # Long closed, so the journals the other probes write are in an open period.
    "fin_closed_periods": {"start_date": "2001-01-01", "end_date": "2001-01-31"},
    "receipt_lines": {"quantity_received": "1"},
    # Work and disposals are recorded against an asset in service (hook_assets).
    "fixed_assets": {"status": "in_service", "placed_in_service_on": "2026-01-15",
                     "book_life_months": "60"},
    # A sale names its evidence (required_when); the probe date is in the past.
    "asset_disposals": {"evidence_refs": "probe bill of sale"},
}


def _schemas():
    found = {}
    for path in sorted(PACKAGES.glob("*/schemas/*.json")):
        schema = json.loads(path.read_text())
        if isinstance(schema, dict) and schema.get("name"):
            found[schema["name"]] = (path.parts[-3], schema)
    return found


SCHEMAS = _schemas()


def _rules():
    rules = []
    for path in sorted(PACKAGES.glob("*/permissions/rules.json")):
        rules.extend(json.loads(path.read_text()).get("rules", []))
    return rules


RULES = _rules()


def _registered_may(action, collection):
    return any(rule.get("effect") == "allow" and rule.get("collection") == collection
               and rule.get("principal") == "registered"
               and (action in rule.get("actions", []) or "*" in rule.get("actions", []))
               for rule in RULES)


def _requirements():
    found = []
    for collection, (_package, schema) in SCHEMAS.items():
        for field in schema.get("fields", []):
            relation = field.get("relation") if isinstance(field, dict) else None
            if isinstance(relation, dict) and relation.get("requires"):
                found.append((collection, field["name"], relation["collection"], relation["requires"]))
    return found


REQUIREMENTS = _requirements()
PROBED = sorted({c for c, *_ in REQUIREMENTS
                 if _registered_may("create", c) or _registered_may("update", c)})


def _target(field):
    relation = field.get("relation")
    if isinstance(relation, str):
        return relation
    if isinstance(relation, dict):
        return relation.get("collection")
    return None


def _value(field):
    kind = str(field.get("type") or "text").lower()
    validation = field.get("validation") or {}
    if field.get("enum"):
        return str(field["enum"][0])
    if kind in ("integer", "int"):
        return str(max(1, int(validation.get("min", 1))))
    if kind in ("number", "float", "currency"):
        return "1"
    if kind == "date":
        return "2026-11-02"
    if kind in ("datetime", "timestamp"):
        return "2026-11-02T10:00:00Z"
    if kind in ("boolean", "bool"):
        return "false"
    # Distinct per row, so a unique key (bank_lines' line hash) never makes
    # one probe refuse the next.
    return f"probe {object_ids.new_uuid4()[:8]}"


# Collections whose `unique` key is their parent pointer (an asset is
# disposed of once; one tax figure per asset and year).
ONE_PER_PARENT = {"asset_disposals", "asset_tax_entries"}


def make(box, owner, collection, cache, **given):
    """A valid row of `collection` owned by `owner`, written in-process (a
    trusted writer: no hook, every schema rule and locked check). Parents
    its required pointers need are made the same way, for the same owner."""
    _package, schema = SCHEMAS[collection]
    record = {"id": object_ids.new_uuid4()}
    # One row per parent (unique): each made row gets parents of its own.
    parents = {} if collection in ONE_PER_PARENT else cache
    for field in schema.get("fields", []):
        name = field["name"]
        if name in given or name == "id" or field.get("type") == "computed" or field.get("read_only"):
            continue
        if name in ("owner_id", "user_id", "created_by"):
            record[name] = owner
            continue
        target = _target(field)
        if target:
            if field.get("required"):
                record[name] = parent(box, owner, target, parents)
            continue
        if field.get("required"):
            record[name] = _value(field)
    record.update(OVERRIDES.get(collection, {}))
    record.update(given)
    if collection == "refunds":
        # Stamped from the payment by hook_refunds on the API path, which an
        # in-process write does not run; LOCKED_CHECK insists on it.
        record["invoice_id"] = object_records.get_collection_record(
            "payments", record["payment_id"], base_dir=box.data_dir)["invoice_id"]
    return object_records.create_collection_record(collection, record, base_dir=box.data_dir)["id"]


def parent(box, owner, collection, cache):
    key = (owner, collection)
    if key not in cache:
        cache[key] = make(box, owner, collection, cache)
    return cache[key]


def registered_may_write(field, owner="ann"):
    """Whether the field's schema permissions let a plain signed-in owner of
    the row write it. A pointer they may not write at all (invoice_lines.
    invoice_id since app-invoices 0.15.0) has no relation check to probe:
    the field permission refuses it first, for ann as much as for mallory."""
    access = object_field_permissions.field_access(
        field, subject=object_permissions.PermissionSubject(user_id=owner),
        policy=object_permissions.PermissionPolicy(access_mode="role_based"),
        record={"owner_id": owner})
    return access in (None, object_field_permissions.EDIT)


def _field(collection, name):
    return next(f for f in SCHEMAS[collection][1].get("fields", []) if f.get("name") == name)


def payload(box, owner, collection, field_name, parent_id, cache):
    """A complete HTTP body for `collection`: required fields filled, other
    required pointers at the writer's own parents, `field_name` at parent_id."""
    _package, schema = SCHEMAS[collection]
    owner_field = next((f for f in schema.get("fields", []) if f.get("name") == "owner_id"), {})
    # The server stamps owner_id from the session; a schema that makes it
    # server-only (thread_comments) refuses a client that sends it.
    body = {} if owner_field.get("permissions") else {"owner_id": owner}
    for field in schema.get("fields", []):
        name = field["name"]
        if name in ("id", "owner_id") or field.get("type") == "computed" or field.get("read_only"):
            continue
        target = _target(field)
        if name == field_name:
            body[name] = parent_id
        elif target:
            if field.get("required"):
                body[name] = parent(box, owner, target, cache)
        elif field.get("required"):
            body[name] = _value(field)
    body.update(OVERRIDES.get(collection, {}))
    # Only what a signed-in owner may write: a staff-only field (an
    # invoice's status and total since app-invoices 0.15.0) would be refused
    # for its own sake and hide the pointer check this probes.
    body = {name: value for name, value in body.items()
            if name == "owner_id" or name not in {f["name"] for f in schema.get("fields", [])}
            or registered_may_write(_field(collection, name), owner)}
    body[field_name] = parent_id
    return body


def refused_by_check(status, body, field_name, target, parent_id):
    if not isinstance(body, dict):
        return False
    if status == 400 and body.get("error") == (
            f"Record field '{field_name}' references a missing record: {target}/{parent_id}"):
        return True
    return status == 403 and body.get("code") == "forbidden" and body.get("field") == field_name


@pytest.fixture(scope="module")
def box():
    packages = sorted({SCHEMAS[c][0] for c in PROBED}
                      | {SCHEMAS[t][0] for c, _f, t, _a in REQUIREMENTS if c in PROBED})
    with Sandbox(packages) as sandbox:
        sandbox.add_user("ann")
        sandbox.add_user("mallory")
        yield sandbox


@pytest.fixture
def live(box, monkeypatch):
    # conftest points DBBASIC_DATA_DIR at a fresh directory per test; this
    # module shares one installed sandbox, so point it back.
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(box.data_dir))
    return box


def probe(box, collection):
    """[(field, target, action, mallory status/body, ann status/body,
    mallory re-point status/body or None, mallory may read the parent)]"""
    cache = {}
    results = []
    for coll, field_name, target, action in REQUIREMENTS:
        if coll != collection:
            continue
        if not registered_may_write(_field(coll, field_name)):
            continue
        anns = parent(box, "ann", target, cache)
        readable = box.call("mallory", "GET", f"/collections/{target}/records/{anns}")[0] == 200
        path = f"/collections/{collection}/records"
        mallory = ann = repoint = None
        if _registered_may("create", collection):
            mallory = box.call("mallory", "POST", path,
                               payload(box, "mallory", collection, field_name, anns, cache))
            ann = box.call("ann", "POST", path, payload(box, "ann", collection, field_name, anns, cache))
        if _registered_may("update", collection):
            own = make(box, "mallory", collection, cache)
            repoint = box.call("mallory", "PUT", f"{path}/{own}", {field_name: anns})
        results.append((field_name, target, action, mallory, ann, repoint, readable, anns))
    return results


@pytest.mark.parametrize("collection", PROBED)
def test_a_registered_user_cannot_point_a_row_at_a_record_she_may_not_act_on(live, collection):
    for field_name, target, action, mallory, ann, repoint, readable, anns in probe(live, collection):
        where = f"{collection}.{field_name} -> {target} ({action})"
        let_through = readable and action == "read"
        for answer in (mallory, repoint):
            if answer is None:
                continue
            refused = refused_by_check(*answer, field_name, target, anns)
            assert refused != let_through, (where, answer)
        # ann pointing at her OWN parent is let through -- where a signed-in
        # owner may act on that parent at all. A payment is read-only to its
        # owner since app-payments 0.8.0 (the owner is usually the customer
        # who paid), so a dispute naming one is staff's to file.
        if ann is not None and _registered_may(action, target):
            assert not refused_by_check(*ann, field_name, target, anns), (where, ann)


def test_every_collection_with_a_requirement_is_probed():
    """A requirement on a collection no registered user may write is real
    (an operator may grant one) but has nothing to probe here; the list is
    the shipped ones a registered user can reach."""
    assert "disputes" in PROBED and "stock_moves" in PROBED
    # Refunds and payments are staff-only since app-payments 0.7.0 / 0.8.0 (no
    # registered create or update), so their pointer checks are pinned in
    # tests/test_relation_requires.py with a role granted create, rather than
    # probed here.
    assert "refunds" not in PROBED and "payments" not in PROBED
