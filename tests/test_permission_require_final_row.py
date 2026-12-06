"""A require is judged again on the row exactly as storage writes it.

The record API's gates ask the engine about the row as sent (create) and
about the stored row and the row with the changes applied (update). Then the
collection's pre-write hook runs, and storage fills in computed fields. Either
can change a field a require judges after every gate has passed: a hook that
moves a row to another account, a computed field derived from one that
changed. object_server passes object_records a row check
(_final_row_require_check) that asks the require rules once more, under the
write lock, of the final row; a refusal is a 403 and nothing is written.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_identity
import object_records
from scripts.try_package import Sandbox

HOOK = '''\
def BEFORE_WRITE(request):
    record = dict(request["record"] or {})
    if "move-to-globex" in str(record.get("note") or ""):
        return {"record": {**record, "account_id": "globex"}}
    return None
'''

SCHEMA = {"name": "widgets", "version": 1, "fields": [
    {"name": "id"}, {"name": "note", "type": "text"}, {"name": "account_id", "type": "text"},
    {"name": "owner_id", "type": "text"},
    {"name": "tenant", "type": "computed", "formula": "account_id"},
], "hooks": {"before_write": "hook_widgets"}}

ALLOW = {"effect": "allow", "principal": "registered", "actions": ["read", "create", "update"],
         "collection": "widgets", "reason": "every signed-in user"}
FENCE_ON_ACCOUNT = {"effect": "require", "principal": "registered", "actions": ["create", "update"],
                    "collection": "widgets", "row_filter": {"account_id": "$account_id"},
                    "reason": "own account only"}
FENCE_ON_TENANT = {**FENCE_ON_ACCOUNT, "row_filter": {"tenant": "$account_id"}, "reason": "own tenant only"}
RECORDS = "/collections/widgets/records"


def _package(root: Path, rules) -> Path:
    package = root / "app-widgets"
    for folder in ("schemas", "permissions", "objects/hook"):
        (package / folder).mkdir(parents=True, exist_ok=True)
    (package / "objects" / "hook" / "widgets.py").write_text(HOOK)
    (package / "schemas" / "widgets.json").write_text(json.dumps(SCHEMA))
    (package / "permissions" / "rules.json").write_text(json.dumps({"rules": rules}))
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "app-widgets", "name": "Widgets", "version": "0.1.0", "dron": "0.3",
        "objects": [{"id": "hook_widgets", "path": "objects/hook/widgets.py"}],
        "schemas": [{"collection": "widgets", "path": "schemas/widgets.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
    }))
    return root


@pytest.fixture
def make_box(tmp_path):
    boxes = []

    def make(*rules):
        box = Sandbox(["app-widgets"], packages_dir=_package(tmp_path / f"p{len(boxes)}", [ALLOW, *rules]))
        box.__enter__()
        boxes.append(box)
        for account in ("acme", "globex"):
            object_identity.create_account({"account_id": account, "name": account}, base_dir=box.data_dir)
        object_identity.create_user({"user_id": "ann", "account_id": "acme"}, base_dir=box.data_dir)
        import object_api_keys
        _, box.tokens["ann"] = object_api_keys.create_api_key("ann", "try", base_dir=box.data_dir)
        box.add_user("root", roles=["admin"])
        status, body = box.call("admin", "POST", RECORDS, {"id": "w1", "note": "n", "account_id": "acme",
                                                           "owner_id": "ann"})
        assert status == 201, body
        return box

    yield make
    for box in boxes:
        box.__exit__(None, None, None)


def _stored(box, record_id):
    try:
        return object_records.get_collection_record("widgets", record_id, base_dir=box.data_dir)
    except object_records.RecordNotFoundError:
        return None


def test_a_hook_that_moves_a_created_row_out_of_the_fence_is_refused_and_nothing_is_written(make_box):
    box = make_box(FENCE_ON_ACCOUNT)
    status, body = box.call("ann", "POST", RECORDS, {"id": "w2", "note": "move-to-globex", "account_id": "acme"})
    assert (status, body.get("code")) == (403, "forbidden"), body
    assert "own account only" in body["error"]
    assert _stored(box, "w2") is None


def test_a_hook_that_moves_an_updated_row_out_of_the_fence_is_refused_and_nothing_is_written(make_box):
    box = make_box(FENCE_ON_ACCOUNT)
    status, body = box.call("ann", "PUT", f"{RECORDS}/w1", {"note": "move-to-globex"})
    assert (status, body.get("code")) == (403, "forbidden"), body
    assert _stored(box, "w1")["account_id"] == "acme"
    assert _stored(box, "w1")["note"] == "n"


def test_a_computed_field_the_fence_judges_is_judged_as_computed(make_box):
    """The gates see the stored tenant (acme) on the candidate row; storage
    computes it from the new account_id. Only the final row says globex."""
    box = make_box(FENCE_ON_TENANT)
    status, body = box.call("ann", "PUT", f"{RECORDS}/w1", {"account_id": "globex"})
    assert (status, body.get("code")) == (403, "forbidden"), body
    assert _stored(box, "w1")["account_id"] == "acme"


def test_writes_inside_the_fence_land_and_an_admin_role_passes(make_box):
    box = make_box(FENCE_ON_ACCOUNT)
    assert box.call("ann", "PUT", f"{RECORDS}/w1", {"note": "fine"})[0] == 200
    assert box.call("ann", "POST", RECORDS, {"id": "w3", "note": "ok", "account_id": "acme"})[0] == 201
    assert box.call("root", "PUT", f"{RECORDS}/w1", {"note": "move-to-globex"})[0] == 200
    assert _stored(box, "w1")["account_id"] == "globex"


def test_without_a_require_rule_no_row_check_is_passed():
    import object_permissions
    import object_server
    check = {"enforced": True, "subject": object_permissions.PermissionSubject(user_id="ann"),
             "policy": object_permissions.policy_from_dict({"rules": [ALLOW]})}
    assert object_server._final_row_require_check(check, "update", collection="widgets", now=None) is None
    assert object_server._final_row_require_check({**check, "enforced": False}, "update",
                                                  collection="widgets", now=None) is None


def test_the_row_check_runs_under_the_records_file_lock_on_create_and_update(make_box):
    """The check is atomic with the write it guards, as the unique and
    locked checks are: it runs holding the records file lock."""
    box = make_box()
    held = []

    def check(row):
        held.append(getattr(object_records._LOCK_STATE, "file_depth", 0) > 0)
        return None

    object_records.create_collection_record("widgets", {"id": "w9", "note": "x", "account_id": "acme"},
                                            base_dir=box.data_dir, row_check=check)
    object_records.update_collection_record("widgets", "w9", {"note": "y"},
                                            base_dir=box.data_dir, row_check=check)
    assert held == [True, True]
