"""Who owns a record you create, through HTTP with enforcement on.

Found by a simulated nonprofit: a treasurer (role grant to create
donations, no row filter) created a donation with `owner_id` naming the
donor and got 201 -- with the server having silently rewritten owner_id to
the treasurer. Other runs saw the opposite surprise: a plain member's
create WITHOUT owner_id was refused "no matching role rule", because the
rule (`owner_id: $user_id`) was asked about a row with no owner and the
stamp came after the check.

The rule now (docs/permissions-model.md, "Who owns a record you create"):

- omitted or blank: the caller owns it, stamped before the check;
- the caller's own id: as sent;
- someone else's id: kept exactly as sent, and refused unless a rule with
  `"on_behalf": true` (or an admin role) lets the caller enter records for
  others. Never silently rewritten.
- the admin token is not a person: whatever it sends is kept.
"""

import json

import pytest

import object_permissions
from scripts.try_package import Sandbox

RECORDS = "/collections/donations/records"

OWN_ROWS = {"effect": "allow", "principal": "registered",
            "actions": ["create", "read"], "collection": "donations",
            "row_filter": {"owner_id": "$user_id"},
            "reason": "members record and read their own pledges"}
TREASURER = {"effect": "allow", "principal": "role:treasurer",
             "actions": ["create", "read"], "collection": "donations",
             "reason": "the treasurer enters donations"}


def _package(root, rules):
    pkg = root / "donations"
    (pkg / "schemas").mkdir(parents=True)
    (pkg / "permissions").mkdir()
    (pkg / "dbbasic-package.json").write_text(json.dumps({
        "id": "donations", "name": "Donations", "version": "0.1.0",
        "schemas": [{"collection": "donations", "path": "schemas/donations.json"}],
        "permissions": [{"path": "permissions/rules.json"}]}))
    (pkg / "schemas" / "donations.json").write_text(json.dumps({
        "name": "donations", "version": 1,
        "fields": [{"name": "id"}, {"name": "amount_cents", "type": "integer"},
                   {"name": "fund", "type": "text"},
                   {"name": "owner_id", "type": "text"}]}))
    (pkg / "permissions" / "rules.json").write_text(json.dumps({"rules": rules}))
    return root


@pytest.fixture()
def box_with(tmp_path):
    boxes = []

    def make(*rules):
        assert not boxes, "one box per test: a Sandbox sets process environment"
        box = Sandbox(["donations"], packages_dir=_package(tmp_path, list(rules)))
        box.__enter__()
        boxes.append(box)
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("tess", roles=["treasurer"])
        box.add_user("olive", roles=["admin"])
        return box

    yield make
    for box in boxes:
        box.__exit__(None, None, None)


def _rows(box):
    status, body = box.call("admin", "GET", RECORDS)
    assert status == 200
    return body["records"]


# -- a plain registered user -------------------------------------------------

def test_a_create_without_owner_id_is_owned_by_the_caller(box_with):
    """The confusing 403: the member's own-rows rule was asked about a row
    with no owner. The stamp now happens before the check."""
    box = box_with(OWN_ROWS)
    status, body = box.call("ann", "POST", RECORDS, {"amount_cents": 500})
    assert status == 201, body
    assert body["record"]["owner_id"] == "ann"
    status, body = box.call("ann", "POST", RECORDS, {"amount_cents": 500, "owner_id": ""})
    assert status == 201, body
    assert body["record"]["owner_id"] == "ann"


def test_a_create_naming_the_caller_is_kept(box_with):
    box = box_with(OWN_ROWS)
    status, body = box.call("ann", "POST", RECORDS, {"amount_cents": 500, "owner_id": "ann"})
    assert status == 201, body
    assert body["record"]["owner_id"] == "ann"


UNFILTERED = {"effect": "allow", "principal": "registered",
              "actions": ["create"], "collection": "donations",
              "reason": "anyone signed in may pledge"}


@pytest.mark.parametrize("rule", [OWN_ROWS, UNFILTERED], ids=["own-rows", "unfiltered"])
def test_a_registered_user_cannot_create_a_row_owned_by_someone_else(box_with, rule):
    """Even with a create grant that has no row filter at all: a row owned
    by bob is bob's to read, change and delete (the owner fallback), so
    planting one is not a create the member was granted."""
    box = box_with(rule)
    status, body = box.call("ann", "POST", RECORDS, {"amount_cents": 1, "owner_id": "bob"})
    assert status == 403, body
    assert _rows(box) == []


# -- staff entering records for others ---------------------------------------

def test_a_role_without_on_behalf_is_refused_not_rewritten(box_with):
    """The reported bug: 201 with owner_id quietly changed to the
    treasurer's own. Now the treasurer is told, and nothing is written."""
    box = box_with(OWN_ROWS, TREASURER)
    status, body = box.call("tess", "POST", RECORDS, {"amount_cents": 2500, "owner_id": "bob"})
    assert status == 403, body
    assert body["code"] == "forbidden"
    assert body["field"] == "owner_id"
    assert "on_behalf" in body["error"]
    assert _rows(box) == []


def test_a_role_granted_on_behalf_creates_the_row_for_its_owner(box_with):
    box = box_with(OWN_ROWS, {**TREASURER, "on_behalf": True})
    status, body = box.call("tess", "POST", RECORDS, {"amount_cents": 2500, "owner_id": "bob"})
    assert status == 201, body
    assert body["record"]["owner_id"] == "bob"
    # It is bob's now: his own-rows rule shows it to him, and not to ann.
    _, mine = box.call("bob", "GET", RECORDS)
    assert [row["owner_id"] for row in mine["records"]] == ["bob"]
    _, hers = box.call("ann", "GET", RECORDS)
    assert hers["records"] == []
    # Omitting owner_id still means "mine".
    status, body = box.call("tess", "POST", RECORDS, {"amount_cents": 1})
    assert status == 201 and body["record"]["owner_id"] == "tess"


def test_an_on_behalf_grant_is_bounded_by_its_row_filter(box_with):
    box = box_with({**TREASURER, "on_behalf": True, "row_filter": {"fund": "general"}})
    status, _ = box.call("tess", "POST", RECORDS,
                         {"amount_cents": 1, "fund": "general", "owner_id": "bob"})
    assert status == 201
    status, _ = box.call("tess", "POST", RECORDS,
                         {"amount_cents": 1, "fund": "building", "owner_id": "bob"})
    assert status == 403


def test_an_explicit_deny_beats_an_on_behalf_grant(box_with):
    deny = {"effect": "deny", "principal": "role:treasurer", "actions": ["create"],
            "collection": "donations", "row_filter": {"fund": "restricted"},
            "reason": "restricted funds are entered by the board"}
    box = box_with({**TREASURER, "on_behalf": True}, deny)
    status, _ = box.call("tess", "POST", RECORDS,
                         {"amount_cents": 1, "fund": "restricted", "owner_id": "bob"})
    assert status == 403
    assert _rows(box) == []


def test_an_admin_may_create_for_anyone(box_with):
    box = box_with(OWN_ROWS)
    status, body = box.call("olive", "POST", RECORDS, {"amount_cents": 1, "owner_id": "bob"})
    assert status == 201, body
    assert body["record"]["owner_id"] == "bob"
    status, body = box.call("admin", "POST", RECORDS, {"amount_cents": 1, "owner_id": "bob"})
    assert status == 201, body
    assert body["record"]["owner_id"] == "bob"


# -- the grant is narrow, and a wrong one is an invalid policy ---------------

@pytest.mark.parametrize("change", [
    {"principal": "registered"},
    {"principal": "public"},
    {"principal": "owner"},
    {"principal": "subscription:pro"},
    {"effect": "deny"},
    {"actions": ["read"]},
    {"collection": None},
    {"on_behalf": "yes"},
    {"on_behalf": 1},
])
def test_an_on_behalf_rule_outside_staff_entry_is_refused(change):
    """Fail closed: a rule that would let a population (everyone signed
    in, every subscriber) create rows owned by anyone is not a narrower
    grant that happens to match nothing; it is a policy error."""
    rule = {**TREASURER, "on_behalf": True, **change}
    rule = {key: value for key, value in rule.items() if value is not None}
    with pytest.raises(ValueError):
        object_permissions.rule_from_dict(rule)


def test_on_behalf_round_trips_and_leaves_older_rules_unchanged():
    rule = object_permissions.rule_from_dict({**TREASURER, "on_behalf": True})
    assert rule.on_behalf is True
    assert object_permissions.rule_to_dict(rule)["on_behalf"] is True
    plain = object_permissions.rule_from_dict(TREASURER)
    assert "on_behalf" not in object_permissions.rule_to_dict(plain)


# -- changing who owns a record on update ------------------------------------
#
# Measured before: a role with an unconditional update grant (a billing
# manager on invoices, a manager on expenses and time logs, an assignee on a
# task) could PUT owner_id and hand the row to any user, 200. Changing
# owner_id now needs what creating the row with that owner_id needs.

CLERK = {"effect": "allow", "principal": "role:treasurer",
         "actions": ["create", "read", "update"], "collection": "donations",
         "reason": "the treasurer enters and corrects donations"}


def _donation(box, owner="bob", fund="general"):
    status, body = box.call("admin", "POST", RECORDS,
                            {"amount_cents": 100, "fund": fund, "owner_id": owner})
    assert status == 201, body
    return body["record"]


def _put(box, user, record_id, changes):
    return box.call(user, "PUT", f"{RECORDS}/{record_id}", changes)


def _owner(box, record_id):
    status, body = box.call("admin", "GET", f"{RECORDS}/{record_id}")
    assert status == 200, body
    return body["record"]["owner_id"]


@pytest.mark.parametrize("new_owner", ["ann", "tess", ""], ids=["to-another", "to-self", "to-nobody"])
def test_an_unconditional_update_grant_cannot_change_the_owner(box_with, new_owner):
    box = box_with(OWN_ROWS, CLERK)
    row = _donation(box)
    status, body = _put(box, "tess", row["id"], {"owner_id": new_owner, "fund": "building"})
    assert status == 403, body
    assert (body["code"], body["field"]) == ("forbidden", "owner_id")
    assert _owner(box, row["id"]) == "bob"
    status, body = box.call("admin", "GET", f"{RECORDS}/{row['id']}")
    assert body["record"]["fund"] == "general"  # nothing of the PUT was written


def test_the_same_grant_still_edits_and_may_send_the_owner_back_unchanged(box_with):
    """An honest client PUTs the whole record it read."""
    box = box_with(OWN_ROWS, CLERK)
    row = _donation(box)
    status, body = _put(box, "tess", row["id"], {**row, "fund": "building"})
    assert status == 200, body
    assert (body["record"]["owner_id"], body["record"]["fund"]) == ("bob", "building")


def test_an_on_behalf_grant_may_change_the_owner_within_its_row_filter(box_with):
    box = box_with(OWN_ROWS, {**CLERK, "on_behalf": True, "row_filter": {"fund": "general"}})
    row = _donation(box)
    status, body = _put(box, "tess", row["id"], {"owner_id": "ann"})
    assert status == 200, body
    assert _owner(box, row["id"]) == "ann"
    other = _donation(box, fund="building")
    status, _ = _put(box, "tess", other["id"], {"owner_id": "ann"})
    assert status == 403
    assert _owner(box, other["id"]) == "bob"


def test_an_admin_may_change_the_owner(box_with):
    box = box_with(OWN_ROWS, CLERK)
    row = _donation(box)
    status, body = _put(box, "olive", row["id"], {"owner_id": "ann"})
    assert status == 200, body
    status, body = _put(box, "admin", row["id"], {"owner_id": "tess"})
    assert status == 200, body
    assert _owner(box, row["id"]) == "tess"


def test_an_owner_still_cannot_give_a_row_away(box_with):
    box = box_with({**OWN_ROWS, "actions": ["create", "read", "update"]})
    row = _donation(box, owner="ann")
    status, _ = _put(box, "ann", row["id"], {"owner_id": "bob"})
    assert status == 403
    assert _owner(box, row["id"]) == "ann"
