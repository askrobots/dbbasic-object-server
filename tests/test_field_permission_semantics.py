"""The write-side field-permission semantics docs/permissions-model.md states.

These are KNOWN LIMITS pending the owner's rule-combining design, pinned so the
page stays true until that design changes them (then both change together).
Each test is one sentence of the page's "Field permissions on writes" section.
"""

import json
import shutil
from pathlib import Path

from scripts import new_package
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
RECORDS = "/collections/tickets/records"
SECRET = {"name": "secret", "type": "text",
          "permissions": {"owner": "edit", "role:auditor": "read", "default": "hidden"}}


def build(tmp_path, *, field=SECRET, rule_extra=None):
    root = tmp_path / "packages"
    for name in ("app-nav", "app-views"):
        shutil.copytree(ROOT / "packages" / name, root / name)
    package = new_package.create_package("app-tickets", packages_dir=root)
    schema_path = package / "schemas" / "tickets.json"
    schema = json.loads(schema_path.read_text())
    schema["fields"].append(field)
    schema_path.write_text(json.dumps(schema))
    if rule_extra:
        rules_path = package / "permissions" / "rules.json"
        rules = json.loads(rules_path.read_text())
        rules["rules"][0].update(rule_extra)
        rules_path.write_text(json.dumps(rules))
    return root


def test_only_submitted_keys_are_checked_and_create_is_checked_too(tmp_path):
    with Sandbox(["app-tickets"], packages_dir=build(tmp_path, field={
            "name": "secret", "type": "text", "permissions": {"owner": "read"}})) as box:
        box.add_user("ann")
        status, body = box.call("ann", "POST", RECORDS, {"title": "a", "owner_id": "ann", "secret": "x"})
        assert (status, body["denied_fields"]) == (403, ["secret"])               # create is checked
        status, body = box.call("ann", "POST", RECORDS, {"title": "a", "owner_id": "ann"})
        assert status == 201                                                      # an unsent key is not
        path = f"{RECORDS}/{body['record']['id']}"
        assert box.call("ann", "PUT", path, {"title": "b"})[0] == 200             # only title was submitted
        status, body = box.call("ann", "PUT", path, {"title": "c", "secret": "x"})
        assert (status, body["denied_fields"]) == (403, ["secret"])
        assert box.call("ann", "PUT", path, {"secret": ""})[0] == 403             # even sending it back blank


def test_the_most_restrictive_of_a_subjects_principals_wins_so_an_owner_with_a_role_loses_edit(tmp_path):
    with Sandbox(["app-tickets"], packages_dir=build(tmp_path)) as box:
        box.add_user("ann")
        box.add_user("carol", roles=["auditor"])
        ann = box.call("ann", "POST", RECORDS, {"title": "a", "owner_id": "ann", "secret": "x"})
        assert ann[0] == 201                                                      # owner only: edit
        carol = box.call("carol", "POST", RECORDS, {"title": "c", "owner_id": "carol", "secret": "x"})
        assert carol[0] == 403 and carol[1]["denied_fields"] == ["secret"]        # owner AND auditor: read wins
        status, body = box.call("carol", "POST", RECORDS, {"title": "c", "owner_id": "carol"})
        assert status == 201                                                      # her own rows, field unsent
        assert box.call("carol", "PUT", f"{RECORDS}/{body['record']['id']}", {"secret": "y"})[0] == 403


def test_an_allow_rules_denied_fields_hide_on_read_and_do_not_limit_writes(tmp_path):
    root = build(tmp_path, field={"name": "memo", "type": "text"}, rule_extra={"denied_fields": ["memo"]})
    with Sandbox(["app-tickets"], packages_dir=root) as box:
        box.add_user("ann")
        status, body = box.call("ann", "POST", RECORDS, {"title": "a", "owner_id": "ann", "memo": "m"})
        assert status == 201                                                      # written
        assert body["record"]["memo"] == "m"                                      # the create answer echoes what was sent
        path = f"{RECORDS}/{body['record']['id']}"
        assert "memo" not in box.call("ann", "GET", path)[1]["record"]            # hidden on read
        assert box.call("ann", "PUT", path, {"memo": "m2"})[0] == 200             # still writable
