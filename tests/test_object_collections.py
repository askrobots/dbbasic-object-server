from pathlib import Path

import pytest

import object_collections
import object_logs
import object_permission_store
import object_permissions


def write_source(path: Path, content: str = "def GET(request):\n    return {}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def write_state(data_dir: Path, object_id: str) -> None:
    state_file = data_dir / "state" / object_id / "state.tsv"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("count\t2\n")


def write_file(data_dir: Path, object_id: str, filename: str, content: bytes = b"hello") -> None:
    file_path = data_dir / "files" / object_id / filename
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(content)


def write_records(data_dir: Path, collection: str, content: str = "id\tname\nr1\tAda\n") -> None:
    records_file = data_dir / "collections" / collection / "records.tsv"
    records_file.parent.mkdir(parents=True, exist_ok=True)
    records_file.write_text(content)


def save_policy(data_dir: Path, policy: object_permissions.PermissionPolicy) -> None:
    object_permission_store.save_policy(policy, base_dir=data_dir)


def by_name(collections: list[dict]) -> dict[str, dict]:
    return {item["name"]: item for item in collections}


def test_list_collections_derives_summaries_from_sources_state_logs_files_and_policy(tmp_path):
    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    write_source(root / "site" / "home.py")
    write_source(root / "site" / "about.py")
    write_source(root / "users" / "42" / "deals.py")
    write_source(root / "users" / "42" / "deals_report.py")
    write_state(data_dir, "site_home")
    object_logs.append_object_log("site_home", "INFO", "served", base_dir=data_dir)
    write_file(data_dir, "site_home", "card.txt")
    write_records(data_dir, "site")
    save_policy(
        data_dir,
        object_permissions.PermissionPolicy(
            access_mode="role_based",
            rules=(
                object_permissions.PermissionRule.allow(
                    "role:admin",
                    {object_permissions.READ, object_permissions.EXECUTE},
                    collection="site",
                ),
                object_permissions.PermissionRule.deny(
                    "public",
                    {object_permissions.UPDATE},
                    collection="site",
                ),
                object_permissions.PermissionRule.allow(
                    "subscription:pro",
                    {object_permissions.READ},
                    collection="deals",
                ),
            ),
        ),
    )

    collections = by_name(
        object_collections.list_collections(base_dir=data_dir, roots=[root])
    )

    assert sorted(collections) == ["deals", "site"]
    assert collections["site"] == {
        "name": "site",
        "object_count": 2,
        "file_count": 1,
        "state_object_count": 1,
        "log_object_count": 1,
        "has_records": True,
        "has_schema": False,
        "owners": ["system"],
        "kinds": {"system": 2},
        "permission": {
            "access_mode": "role_based",
            "combining": "legacy",
            "rule_count": 2,
            "allow_count": 1,
            "deny_count": 1,
            "require_count": 0,
            "actions": ["execute", "read", "update"],
            "principals": ["public", "role:admin"],
        },
    }
    # `deals` exists because a rule names it; user 42's objects are not in it.
    assert collections["deals"]["object_count"] == 0
    assert collections["deals"]["owners"] == []
    assert collections["deals"]["kinds"] == {}
    assert collections["deals"]["permission"]["principals"] == ["subscription:pro"]


def test_user_objects_are_grouped_by_owner_and_never_under_a_system_collection(tmp_path):
    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    write_source(root / "tools" / "export.py")
    write_source(root / "users" / "1" / "tools_cli.py")
    write_source(root / "users" / "1" / "deals.py")
    write_source(root / "users" / "7" / "tools.py")
    write_state(data_dir, "u_1_deals")
    write_file(data_dir, "u_1_tools_cli", "notes.txt")
    save_policy(
        data_dir,
        object_permissions.PermissionPolicy(
            access_mode="role_based",
            rules=(
                object_permissions.PermissionRule.allow(
                    "public", {object_permissions.EXECUTE}, collection="tools"),
            ),
        ),
    )

    collections = by_name(object_collections.list_collections(base_dir=data_dir, roots=[root]))
    names = object_collections.collection_names(base_dir=data_dir, roots=[root])
    tools = object_collections.get_collection("tools", base_dir=data_dir, roots=[root])
    groups = object_collections.list_user_object_groups(base_dir=data_dir, roots=[root])

    # Which names are collections is unchanged (`deals` still is one, record
    # and schema routes rely on it); what changed is who is counted inside.
    assert sorted(collections) == ["deals", "tools"]
    assert names == {"deals", "tools"}
    assert collections["deals"]["object_count"] == 0
    assert collections["deals"]["owners"] == []
    assert collections["deals"]["kinds"] == {}
    assert collections["tools"]["object_count"] == 1
    assert collections["tools"]["owners"] == ["system"]
    assert collections["tools"]["file_count"] == 0
    assert [item["object_id"] for item in tools["objects"]] == ["tools_export"]
    deals = object_collections.get_collection("deals", base_dir=data_dir, roots=[root])
    assert deals["objects"] == []

    assert [group["owner"] for group in groups] == ["1", "7"]
    assert groups[0]["object_count"] == 2
    assert groups[0]["file_count"] == 1
    assert groups[0]["state_object_count"] == 1
    assert groups[0]["log_object_count"] == 0
    assert [item["object_id"] for item in groups[0]["objects"]] == ["u_1_deals", "u_1_tools_cli"]
    assert all(item["owner"] == "1" for item in groups[0]["objects"])
    assert "permission" not in groups[0]
    assert [item["object_id"] for item in groups[1]["objects"]] == ["u_7_tools"]


def test_get_collection_includes_object_details(tmp_path):
    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    write_source(root / "apps" / "widget_counter.py")
    write_state(data_dir, "apps_widget_counter")
    write_file(data_dir, "apps_widget_counter", "nested/widget.json", b"{}")

    collection = object_collections.get_collection("apps", base_dir=data_dir, roots=[root])

    assert collection["name"] == "apps"
    assert collection["object_count"] == 1
    assert collection["has_records"] is False
    assert collection["objects"] == [
        {
            "object_id": "apps_widget_counter",
            "path": "apps/widget_counter.py",
            "owner": "system",
            "kind": "system",
            "state_count": 1,
            "has_logs": False,
            "file_count": 1,
        }
    ]


def test_permission_only_collection_is_listed(tmp_path):
    data_dir = tmp_path / "data"
    root = tmp_path / "objects"
    save_policy(
        data_dir,
        object_permissions.PermissionPolicy(
            rules=(
                object_permissions.PermissionRule.allow(
                    "role:billing",
                    {object_permissions.READ},
                    collection="invoices",
                ),
            ),
        ),
    )

    collections = object_collections.list_collections(base_dir=data_dir, roots=[root])

    assert collections == [
        {
            "name": "invoices",
            "object_count": 0,
            "file_count": 0,
            "state_object_count": 0,
            "log_object_count": 0,
            "has_records": False,
            "has_schema": False,
            "owners": [],
            "kinds": {},
            "permission": {
                "access_mode": "role_based",
                "combining": "legacy",
                "rule_count": 1,
                "allow_count": 1,
                "deny_count": 0,
                "require_count": 0,
                "actions": ["read"],
                "principals": ["role:billing"],
            },
        }
    ]


def test_record_only_collection_is_listed(tmp_path):
    data_dir = tmp_path / "data"
    root = tmp_path / "objects"
    write_records(data_dir, "contacts")

    collections = object_collections.list_collections(base_dir=data_dir, roots=[root])

    assert collections == [
        {
            "name": "contacts",
            "object_count": 0,
            "file_count": 0,
            "state_object_count": 0,
            "log_object_count": 0,
            "has_records": True,
            "has_schema": False,
            "owners": [],
            "kinds": {},
            "permission": {
                "access_mode": "role_based",
                "combining": "legacy",
                "rule_count": 0,
                "allow_count": 0,
                "deny_count": 0,
                "require_count": 0,
                "actions": [],
                "principals": [],
            },
        }
    ]


def test_get_collection_rejects_unsafe_names(tmp_path):
    with pytest.raises(object_collections.InvalidCollectionNameError):
        object_collections.get_collection("../bad", base_dir=tmp_path / "data", roots=[])


def test_get_collection_rejects_missing_collections(tmp_path):
    with pytest.raises(object_collections.CollectionNotFoundError):
        object_collections.get_collection("missing", base_dir=tmp_path / "data", roots=[])


def test_schema_defined_collections_are_listed(tmp_path):
    schema_file = tmp_path / "schemas" / "site_routes.json"
    schema_file.parent.mkdir(parents=True)
    schema_file.write_text('{"fields": [{"name": "pattern"}, {"name": "object_id"}]}')

    collections = object_collections.list_collections(base_dir=tmp_path, roots=[tmp_path / "objects"])
    by_name = {item["name"]: item for item in collections}

    assert "site_routes" in by_name
    assert by_name["site_routes"]["has_schema"] is True
    assert by_name["site_routes"]["has_records"] is False
    assert by_name["site_routes"]["object_count"] == 0
