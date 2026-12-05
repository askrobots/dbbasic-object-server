"""Configuration that saves cleanly and does not do what was meant is said so:
at save ("warnings" in the PUT answer), and for what is stored
(GET /permissions/status: policy.findings for the policy, schemas.warnings for
schemas).

Found by a simulation (2026-12-05) of a bakery owner setting up cake
pre-orders from the docs alone. Every rule and schema below was accepted
without a word and each did something other than what she meant:

- F1: customers read and update "their own" orders (customer_id is $user_id),
  and any signed-in user may create an order. A customer then created an order
  under another customer's id, and it appeared in that customer's list.
- F6: a row_filter on `customer_idd`. Every customer's list went empty.
- F7: a field's permissions naming `role:employe`. The employee lost the field.
- F4: an order sent with `"is_admin": true`. It was stored, and every row
  gained the column.

"Record and warn, never decide": a warning refuses nothing and changes no
decision. The one refusal here is opt-in, per schema: `"additional_fields":
"refuse"`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import object_permissions
import object_schemas

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_policy_strict_save import Box  # noqa: E402

ORDERS = "cake_orders"
OWN = {"customer_id": "$user_id"}
STAFF = [{"effect": "allow", "principal": "role:owner", "actions": ["*"], "collection": ORDERS},
         {"effect": "allow", "principal": "role:employee", "actions": ["read", "update"],
          "collection": ORDERS}]
CREATE = {"effect": "allow", "principal": "registered", "actions": ["create"], "collection": ORDERS}
READ_OWN = {"effect": "allow", "principal": "registered", "actions": ["read", "update"],
            "collection": ORDERS, "row_filter": OWN}
ROLES = {"1": ["owner"], "4": ["employee"]}


def user(user_id, *roles):
    headers = [("x-dbbasic-user-id", str(user_id))]
    return headers + ([("x-dbbasic-roles", ",".join(roles))] if roles else [])


def schema(*, deposit_edit=("role:owner", "role:employee"), **root):
    return {"schema": {"name": ORDERS, **root, "fields": [
        {"name": "id"},
        {"name": "customer_id", "type": "text"},
        {"name": "cake_type", "type": "enum", "enum": ["vanilla", "chocolate", "carrot"]},
        {"name": "deposit_cents", "type": "integer",
         "permissions": {"default": "read", "edit": list(deposit_edit)}},
    ]}}


class Bakery(Box):
    def __init__(self, tmp_path, monkeypatch, **root):
        super().__init__(tmp_path, monkeypatch)
        self.put_schema(**root)

    def put_schema(self, **kwargs):
        status, body = self.call(f"/schemas/{ORDERS}", "PUT", schema(**kwargs), self.admin)
        assert status == 200, body
        return body

    def save(self, *rules, user_roles=ROLES):
        status, body = self.call("/permissions/policy", "PUT", {
            "access_mode": "role_based", "user_roles": user_roles,
            "rules": [dict(rule) for rule in rules]}, self.admin)
        assert status == 200, body
        return body["warnings"]

    def status(self):
        status, body = self.call("/permissions/status", headers=self.admin)
        assert status == 200, body
        return body

    def policy_warnings(self):
        return [f for f in self.status()["policy"]["findings"] if f.get("kind") == "warning"]

    def order(self, as_user, **fields):
        return self.call(f"/collections/{ORDERS}/records", "POST",
                         {"cake_type": "vanilla", **fields}, user(as_user))

    def sees(self, as_user):
        status, body = self.call(f"/collections/{ORDERS}/records", headers=user(as_user))
        assert status == 200, body
        return sorted(record["customer_id"] for record in body["records"])


def keyed(warnings, key):
    return [warning for warning in warnings if warning["key"] == key]


# ---- F1: rules that do not fit together ------------------------------------------


def test_a_create_rule_that_does_not_check_the_field_the_read_rule_filters_on_is_warned(
        tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    warnings = box.save(*STAFF, CREATE, READ_OWN)

    [warning] = keyed(warnings, "row_filter")
    assert warning["index"] == 2 and warning["kind"] == "warning" and warning["serious"] is False
    # Both rules are named, and what goes wrong, and the exact fix.
    assert warning["message"] == (
        "rule 2 lets registered create rows in cake_orders with any customer_id, but rule 3 "
        "limits read and update to rows whose customer_id is the caller's own")
    assert "names another user in customer_id" in warning["today"]
    assert "appears among that user's rows" in warning["today"]
    assert warning["fix"].startswith('add "row_filter": {"customer_id": "$user_id"} to rule 2')
    # Listed for the stored policy too.
    assert warning in box.policy_warnings()

    # A warning decides nothing: the hole it describes is still open ...
    assert box.order(2, customer_id="2")[0] == 201
    assert box.order(2, customer_id="3")[0] == 201
    assert box.sees(3) == ["3"]  # user 2's row, in user 3's list

    # ... and the fix it names closes it and clears it.
    fixed = box.save(*STAFF, {**CREATE, "row_filter": OWN}, READ_OWN)
    assert keyed(fixed, "row_filter") == [] and keyed(box.policy_warnings(), "row_filter") == []
    status, body = box.order(2, customer_id="3")
    assert status == 403, body
    assert box.order(2, customer_id="2")[0] == 201


def test_the_create_rule_is_warned_whichever_rule_comes_first_and_for_a_filter_on_another_field(
        tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    other_filter = {**CREATE, "row_filter": {"cake_type": "vanilla"}}
    [warning] = keyed(box.save(READ_OWN, other_filter), "row_filter")
    assert warning["index"] == 1 and "rule 0 limits" in warning["message"]
    # The fix keeps the filter the rule already has.
    assert '{"cake_type": "vanilla", "customer_id": "$user_id"}' in warning["fix"]


def test_rules_that_fit_together_are_not_warned(tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    staff_create = {**CREATE, "principal": "role:employee"}
    for rules in (
        (READ_OWN, {**CREATE, "row_filter": OWN}),
        # Staff entering orders for customers: another principal, on purpose.
        (READ_OWN, staff_create),
        (READ_OWN, {**staff_create, "on_behalf": True}),
        # A filter that is not about whose row it is.
        ({**READ_OWN, "row_filter": {"cake_type": "vanilla"}}, {**CREATE, "row_filter": OWN}),
        # A deny, or a create for one object, is not a create rule to fix.
        (READ_OWN, {**CREATE, "effect": "deny"}),
    ):
        assert keyed(box.save(*STAFF, *rules), "row_filter") == [], rules


def test_owner_id_is_left_alone_where_the_server_protects_it_and_warned_where_it_does_not():
    """A collection that declares owner_id has it filled in and a create
    naming somebody else refused, so the same pair of rules is safe there."""
    rules = [{**CREATE, "collection": "orders"},
             {**READ_OWN, "collection": "orders", "row_filter": {"owner_id": "$user_id"}}]
    payload = {"access_mode": "role_based", "rules": rules}

    def warned(**context):
        return keyed(object_permissions.policy_warnings(payload, **context), "row_filter")

    assert warned(declared_fields={"orders": {"id", "owner_id"}}) == []
    assert warned() == []  # the schema is not known: the benefit of the doubt
    [warning] = warned(declared_fields={"orders": {"id", "name"}}, stored_fields={"orders": {"owner_id"}})
    assert "any owner_id" in warning["message"]


# ---- F6: a row_filter on a field the collection does not have ---------------------


def test_a_row_filter_on_a_field_the_schema_does_not_have_is_warned_with_did_you_mean(
        tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    typo = {**READ_OWN, "row_filter": {"customer_idd": "$user_id"}}
    warnings = box.save(*STAFF, {**CREATE, "row_filter": OWN}, typo)

    [warning] = keyed(warnings, "row_filter")
    assert warning["index"] == 3
    assert warning["message"] == "row_filter field 'customer_idd' is not a field of cake_orders"
    assert "matches no row" in warning["today"]
    assert "did you mean 'customer_id'?" in warning["fix"]
    assert warning in box.policy_warnings()
    # Saved as written and decided as before: the customer sees nothing.
    assert box.order(2, customer_id="2")[0] == 201
    assert box.sees(2) == []


def test_a_stored_column_counts_as_a_field_and_a_collection_with_no_schema_is_not_judged(
        tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    box.save(*STAFF)
    # The schema is loose: the owner stores a column it does not declare.
    assert box.call(f"/collections/{ORDERS}/records", "POST",
                    {"cake_type": "vanilla", "shop": "north"}, user(1, "owner"))[0] == 201
    by_shop = {**READ_OWN, "row_filter": {"shop": "north"}}
    assert keyed(box.save(*STAFF, by_shop), "row_filter") == []
    # `contacts` has records and no schema: there is no list of fields to check against.
    loose = {**READ_OWN, "collection": "contacts", "row_filter": {"anything": "$user_id"}}
    assert keyed(box.save(*STAFF, loose), "row_filter") == []


# ---- F7: a role in a field's permissions that nobody holds ------------------------


def test_a_misspelt_role_in_field_permissions_is_warned_at_save_and_on_status(tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    box.save(*STAFF, {**CREATE, "row_filter": OWN}, READ_OWN)
    assert box.put_schema()["warnings"] == [] and box.status()["schemas"]["warnings"] == []

    body = box.put_schema(deposit_edit=("role:owner", "role:employe"))
    [warning] = body["warnings"]
    assert warning["collection"] == ORDERS and warning["field"] == "deposit_cents"
    assert warning["key"] == "permissions" and warning["kind"] == "warning" and warning["serious"] is False
    assert "the role 'employe'" in warning["message"]
    assert "did you mean 'employee'?" in warning["fix"]
    assert box.status()["schemas"]["warnings"] == [warning]

    # Saved as written and decided as before: the employee has lost the field.
    assert box.order(2, customer_id="2", id="o1")[0] == 201
    status, refused = box.call(f"/collections/{ORDERS}/records/o1", "PUT", {"deposit_cents": 2500},
                               user(4, "employee"))
    assert status == 403 and refused.get("denied_fields") == ["deposit_cents"], refused

    assert box.put_schema()["warnings"] == []
    assert box.status()["schemas"]["warnings"] == []


def test_a_role_the_policy_names_or_a_user_holds_is_known_and_no_roles_known_says_nothing():
    saved = object_schemas.normalize_schema(ORDERS, schema(deposit_edit=("role:baker", "manager"))["schema"],
                                            source="manual")
    assert object_schemas.schema_warnings(saved, known_roles={"baker", "manager"}) == []
    assert object_schemas.schema_warnings(saved, known_roles=None) == []
    roles = [w["message"] for w in object_schemas.schema_warnings(saved, known_roles={"baker"})]
    assert len(roles) == 1 and "the role 'manager'" in roles[0]  # a bare name is a role


# ---- F4: a field the schema does not declare ---------------------------------------


def test_an_undeclared_field_is_still_stored_by_default_and_the_status_says_it_is_there(
        tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    box.save(*STAFF, {**CREATE, "row_filter": OWN}, READ_OWN)
    # Loose by default, as every schema has been: packages and imports rely on it.
    status, body = box.order(2, customer_id="2", is_admin=True)
    assert status == 201 and body["record"]["is_admin"] == "True"

    [warning] = box.status()["schemas"]["warnings"]
    assert warning["collection"] == ORDERS and warning["key"] == "fields" and warning["field"] is None
    assert warning["message"] == "cake_orders records hold 1 field(s) the schema does not declare: is_admin"
    assert '"additional_fields": "refuse"' in warning["fix"]
    # The next save of the schema says so too.
    assert box.put_schema()["warnings"] == [warning]


def test_additional_fields_refuse_refuses_a_write_that_names_an_undeclared_field(tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch, additional_fields="refuse")
    box.save(*STAFF, {**CREATE, "row_filter": OWN}, READ_OWN)

    status, body = box.order(2, customer_id="2", is_admin=True)
    assert status == 400
    assert body["error"] == ("Record field 'is_admin' is not a field of cake_orders, and its schema "
                             'refuses undeclared fields ("additional_fields": "refuse")')
    status, body = box.order(2, customer_id="2", cake_typ="vanilla")
    assert status == 400 and "did you mean 'cake_type'?" in body["error"]
    assert box.sees(1) == []  # nothing was written

    # Declared fields are written as before, on create and on update.
    assert box.order(2, customer_id="2", id="o1")[0] == 201
    owner = user(1, "owner")
    assert box.call(f"/collections/{ORDERS}/records/o1", "PUT", {"cake_type": "carrot"}, owner)[0] == 200
    status, body = box.call(f"/collections/{ORDERS}/records/o1", "PUT", {"is_admin": "yes"}, owner)
    assert status == 400 and "'is_admin' is not a field of cake_orders" in body["error"]
    status, body = box.call(f"/collections/{ORDERS}/records/o1", headers=owner)
    assert status == 200 and "is_admin" not in body["record"]


def test_columns_stored_before_the_schema_refused_them_do_not_block_other_updates(tmp_path, monkeypatch):
    box = Bakery(tmp_path, monkeypatch)
    box.save(*STAFF)
    owner = user(1, "owner")
    assert box.call(f"/collections/{ORDERS}/records", "POST",
                    {"id": "o1", "cake_type": "vanilla", "note": "nut free"}, owner)[0] == 201
    body = box.put_schema(additional_fields="refuse")
    assert body["schema"]["additional_fields"] == "refuse"
    [warning] = body["warnings"]  # the column is still there, and still said
    assert "note" in warning["message"] and "new writes naming them are refused" in warning["today"]
    assert box.call(f"/collections/{ORDERS}/records/o1", "PUT", {"cake_type": "carrot"}, owner)[0] == 200
    assert box.call(f"/collections/{ORDERS}/records/o1", "PUT", {"note": "x"}, owner)[0] == 400


@pytest.mark.parametrize("value", ["refused", "strict", True, None])
def test_an_unknown_additional_fields_value_is_refused_at_save(tmp_path, monkeypatch, value):
    box = Bakery(tmp_path, monkeypatch)
    status, body = box.call(f"/schemas/{ORDERS}", "PUT", schema(additional_fields=value), box.admin)
    assert status == 400 and 'must be "allow" or "refuse"' in body["error"]


# ---- the startup log ------------------------------------------------------------------


def test_the_startup_log_names_schema_warnings_beside_the_policy_ones(tmp_path, monkeypatch, capsys):
    import object_server

    box = Bakery(tmp_path, monkeypatch)
    box.save(*STAFF, CREATE, READ_OWN)
    box.put_schema(deposit_edit=("role:employe",))
    capsys.readouterr()
    object_server._note_policy_findings()
    err = capsys.readouterr().err
    assert "Permission policy warning, rule 2 key 'row_filter'" in err and "rule 3" in err
    assert "Schema warning, cake_orders.deposit_cents" in err and "did you mean 'employee'?" in err
