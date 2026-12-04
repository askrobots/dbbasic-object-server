"""A policy that saves and works but is probably not what the operator meant
is saved anyway, with warnings (object_permissions.policy_warnings).

"Record and warn, never decide": a warning is a non-serious finding. It rides
in the save answer ("warnings") and in GET /permissions/status
("policy.findings", kind "warning"); it never refuses a save, never raises an
/admin/status alert, and never changes a decision. `serious` keeps meaning
"allows more than written".
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import object_identity
import object_permission_store
import object_permissions
import object_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_policy_strict_save import Box, policy  # noqa: E402

BROAD_DELETE = {"effect": "allow", "principal": "registered", "actions": ["delete"], "collection": "orders"}
READ_OWN = {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "orders",
            "row_filter": {"owner_id": "$user_id"}}
CUSTOMER = [("x-dbbasic-user-id", "3")]


class OrdersBox(Box):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        orders = self.data / "collections" / "orders"
        orders.mkdir(parents=True)
        (orders / "records.tsv").write_text("id\tname\towner_id\no1\tbagels\t4\no2\tbuns\t3\n")

    def save(self, *rules, **extra):
        status, body = self.call("/permissions/policy", "PUT", {**policy(*rules), **extra}, self.admin)
        assert status == 200, body
        return body

    def warnings(self):
        _, body = self.call("/permissions/status", headers=self.admin)
        return [f for f in body["policy"]["findings"] if f.get("kind") == "warning"]

    def customer_deletes(self, row):
        return self.call(f"/collections/orders/records/{row}", "DELETE", headers=CUSTOMER)[0]


# ---- F1: a broad write with no row filter ----------------------------------


def test_every_signed_in_user_may_delete_every_row_is_warned_not_refused_and_still_allowed(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    body = box.save(BROAD_DELETE)

    [warning] = body["warnings"]
    assert warning["today"] == "every signed-in user can delete every row of orders; the rule has no row_filter"
    assert warning["serious"] is False and warning["kind"] == "warning" and warning["index"] == 0
    assert "row_filter" in warning["fix"]
    assert box.warnings() == [warning]
    # Not an alert, and the engine decides exactly as it did: the delete goes through.
    _, admin_status = box.call("/admin/status", headers=box.admin)
    assert not [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert box.customer_deletes("o1") == 200


def test_a_row_filter_a_role_a_deny_or_one_object_is_not_warned(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    for rule in ({**BROAD_DELETE, "row_filter": {"owner_id": "$user_id"}},
                 {**BROAD_DELETE, "principal": "role:manager"},
                 {**BROAD_DELETE, "effect": "deny"},
                 {**BROAD_DELETE, "object_id": "orders_admin"},
                 {**BROAD_DELETE, "actions": ["read"]}):
        body = box.save(rule, {"effect": "allow", "principal": "role:manager", "actions": ["read"]},
                        user_roles={"1": ["manager"]})
        assert body["warnings"] == [], rule


def test_public_and_every_write_action_are_named(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    body = box.save({**BROAD_DELETE, "principal": "public", "actions": ["*"]})
    [warning] = body["warnings"]
    assert warning["today"] == (
        "everyone, signed in or not can add rows to orders, change every row of orders and "
        "delete every row of orders; the rule has no row_filter")


# ---- F2: a collection that does not exist ----------------------------------


def test_a_misspelt_collection_is_warned_with_did_you_mean_and_decides_as_before(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    deny_typo = {"effect": "deny", "principal": "registered", "actions": ["delete"], "collection": "order"}
    body = box.save({**BROAD_DELETE, "row_filter": {"owner_id": "$user_id"}}, deny_typo)

    [warning] = body["warnings"]
    assert warning["index"] == 1 and warning["key"] == "collection" and warning["serious"] is False
    assert warning["message"] == "collection 'order' does not exist (no schema, no records, no object)"
    assert warning["today"] == "no collection named 'order' exists yet, so this deny protects nothing"
    assert "did you mean 'orders'?" in warning["fix"] and "created later" in warning["fix"]
    assert box.warnings() == [warning]
    # The deny on 'order' protects nothing, exactly as before; the warning changed no decision.
    assert box.customer_deletes("o2") == 200


def test_no_close_name_gives_no_did_you_mean_and_a_collection_created_later_clears_it(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    rule = {"effect": "allow", "principal": "role:manager", "actions": ["read"], "collection": "zzzzzz"}
    [warning] = box.save(rule, user_roles={"1": ["manager"]})["warnings"]
    assert "did you mean" not in warning["fix"]
    assert warning["today"] == "no collection named 'zzzzzz' exists yet, so this allow grants nothing yet"

    schemas = box.data / "schemas"
    schemas.mkdir()
    (schemas / "zzzzzz.json").write_text("{}")
    assert box.warnings() == []


def test_a_package_rules_collection_and_the_starter_policys_are_not_warned(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    shipped = {"effect": "allow", "principal": "role:manager", "actions": ["read"],
               "collection": "inventory", "package": "app-stock"}
    ours = {"effect": "allow", "principal": "role:manager", "actions": ["read"], "collection": "inventory"}
    assert box.save(shipped, ours, user_roles={"1": ["manager"]})["warnings"] == []
    starter = object_permission_store.starter_policy_payload()
    assert box.save(*starter["rules"])["warnings"] == []


# ---- F4: a role nobody holds -----------------------------------------------


def test_a_role_nobody_holds_is_warned_with_did_you_mean(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    manager = {"effect": "allow", "principal": "role:manager", "actions": ["read"], "collection": "orders"}
    stff = {"effect": "allow", "principal": "role:stff", "actions": ["update"], "collection": "orders",
            "row_filter": {"owner_id": "$user_id"}}
    body = box.save(manager, stff, roles={"staff": {}, "manager": {}}, user_roles={"2": ["staff", "manger"]})

    by_key = {(w["index"], w["key"]): w for w in body["warnings"]}
    assert set(by_key) == {(1, "principal"), (None, "user_roles")}
    assert by_key[(1, "principal")]["message"] == "role 'stff' is held by no user and named nowhere else"
    assert "did you mean 'staff'?" in by_key[(1, "principal")]["fix"]
    assert by_key[(None, "user_roles")]["message"] == (
        "role 'manger' is given to a user but no rule and no other user mentions it")
    assert "did you mean 'manager'?" in by_key[(None, "user_roles")]["fix"]
    assert all(w["serious"] is False for w in body["warnings"])
    assert box.warnings() == body["warnings"]


def test_a_role_an_identity_user_holds_or_a_rule_names_is_not_warned(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    object_identity.create_user({"user_id": "usr_sam", "roles": ["baker"]}, base_dir=box.data)
    baker = {"effect": "allow", "principal": "role:baker", "actions": ["read"], "collection": "orders"}
    cashier = {"effect": "allow", "principal": "role:cashier", "actions": ["read"], "collection": "orders"}
    # baker: held by a user. cashier: given in user_roles and named by a rule (each vouches for the other).
    assert box.save(baker, cashier, user_roles={"5": ["cashier"]})["warnings"] == []


def test_a_role_typo_changes_no_decision(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    typo = {"effect": "allow", "principal": "role:stff", "actions": ["delete"], "collection": "orders"}
    box.save(typo, roles={"staff": {}})
    assert box.warnings() and box.customer_deletes("o1") == 403


# ---- F5: exact duplicates ---------------------------------------------------


def test_an_exact_duplicate_rule_is_warned_and_both_are_kept(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    body = box.save(READ_OWN, dict(reversed(list(READ_OWN.items()))))

    [warning] = body["warnings"]
    assert warning["index"] == 1 and warning["message"] == "rule 1 is the same as rule 0"
    assert warning["today"] == "rule 1 is the same as rule 0; it adds nothing and decides nothing"
    assert len(body["policy"]["rules"]) == 2  # saved as written; nothing removed for the operator
    assert box.call("/collections/orders/records", headers=CUSTOMER)[0] == 200


# ---- shape and quiet --------------------------------------------------------


def test_a_clean_policy_has_no_warnings_and_no_alert(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    assert box.save(READ_OWN)["warnings"] == []
    assert box.warnings() == []
    _, admin_status = box.call("/admin/status", headers=box.admin)
    assert not [a for a in admin_status["alerts"] if "Permission policy" in a]


def test_warnings_leave_the_stored_findings_and_the_save_guard_alone(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    box.save(BROAD_DELETE)
    assert object_permission_store.stored_policy_findings(box.data) == []  # DRON mistakes only
    assert [w["kind"] for w in object_permission_store.stored_policy_warnings(box.data)] == ["warning"]
    stored = box.file_text()
    # GET then PUT unchanged saves back, warning again, and writes the same file.
    _, got = box.call("/permissions/policy", headers=box.admin)
    status, again = box.call("/permissions/policy", "PUT", got["policy"], box.admin)
    assert status == 200 and len(again["warnings"]) == 1
    assert json.loads(box.file_text()) == json.loads(stored)


def test_unreadable_context_skips_the_checks_that_need_it():
    rules = [{"effect": "allow", "principal": "role:ghost", "actions": ["read"], "collection": "nowhere"}]
    assert object_permissions.policy_warnings({"rules": rules}) == []
    assert object_permissions.policy_warnings({"rules": "nope"}, collections=set(), held_roles=set()) == []
    assert object_permissions.policy_warnings({"rules": rules}, collections=set()) != []


# ---- F6: a role-based refusal says what was checked --------------------------


def test_a_refusal_names_the_action_and_collection_asked_about_and_nothing_else(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    secret = "made-up reason that must not reach a customer"
    box.save({"effect": "allow", "principal": "role:manager", "actions": ["read"], "collection": "orders",
              "reason": secret}, roles={"manager": {}})

    status, body = box.call("/collections/orders/records/o1", "DELETE", headers=CUSTOMER)
    assert status == 403 and body["code"] == "forbidden"
    assert body["error"] == "no matching role rule for delete on collection orders"
    # A misspelt collection in the caller's own request shows up in the text, so a typo is visible.
    status, body = box.call("/collections/ordres/records", headers=CUSTOMER)
    assert (status, body["error"]) == (403, "no matching role rule for read on collection ordres")
    assert secret not in json.dumps(body) and "manager" not in json.dumps(body)
    assert box.call("/collections/orders/records", headers=CUSTOMER)[0] == 403  # still refused


def test_the_reason_helper_covers_object_and_bare_checks():
    reason = object_permissions._no_role_rule_reason
    assert reason("execute", None, "site_home") == "no matching role rule for execute on object site_home"
    assert reason("read", None, None) == "no matching role rule for read"


def test_a_warning_adds_no_status_warning_line_and_no_alert(tmp_path, monkeypatch):
    box = OrdersBox(tmp_path, monkeypatch)
    box.save(BROAD_DELETE)
    _, status = box.call("/permissions/status", headers=box.admin)
    assert not [w for w in status["warnings"] if "smaller mistake" in w or "more than written" in w]
