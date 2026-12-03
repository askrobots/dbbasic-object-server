import object_field_permissions
import object_permissions


def test_field_access_uses_role_map_and_most_restrictive_match():
    policy = object_permissions.PermissionPolicy(
        roles={"admin": {}, "sales": {}},
        user_roles={"7": ("sales", "admin")},
    )
    subject = object_permissions.PermissionSubject(user_id="7")
    field = {
        "name": "margin",
        "permissions": {
            "admin": "edit",
            "sales": "hidden",
        },
    }

    access = object_field_permissions.field_access(field, subject=subject, policy=policy)

    assert access == object_field_permissions.HIDDEN


def test_field_access_supports_grouped_access_principals_and_default():
    policy = object_permissions.PermissionPolicy()
    owner = object_permissions.PermissionSubject(user_id="7")
    viewer = object_permissions.PermissionSubject(user_id="8", roles=("viewer",))
    field = {
        "name": "notes",
        "permissions": {
            "edit": ["owner"],
            "read": ["role:viewer"],
            "default": "hidden",
        },
    }

    assert object_field_permissions.field_access(
        field,
        subject=owner,
        policy=policy,
        record={"owner_id": "7"},
    ) == object_field_permissions.EDIT
    assert object_field_permissions.field_access(
        field,
        subject=viewer,
        policy=policy,
        record={"owner_id": "7"},
    ) == object_field_permissions.READ
    assert object_field_permissions.field_access(
        field,
        subject=object_permissions.PermissionSubject.anonymous(),
        policy=policy,
        record={"owner_id": "7"},
    ) == object_field_permissions.HIDDEN


def test_denied_write_fields_only_checks_known_schema_fields(tmp_path):
    data_dir = tmp_path / "data"
    schema = data_dir / "schemas" / "invoices.json"
    schema.parent.mkdir(parents=True)
    schema.write_text(
        """
        {
          "fields": [
            {"name": "id"},
            {"name": "memo", "permissions": {"sales": "edit"}},
            {"name": "total", "permissions": {"sales": "read"}},
            {"name": "margin", "permissions": {"sales": "hidden"}}
          ]
        }
        """
    )
    subject = object_permissions.PermissionSubject(user_id="7", roles=("sales",))
    policy = object_permissions.PermissionPolicy()

    denied = object_field_permissions.denied_write_fields(
        "invoices",
        ["id", "memo", "total", "margin", "custom"],
        subject=subject,
        policy=policy,
        base_dir=data_dir,
    )

    assert denied == ["margin", "total"]


# --- redact_record parses a schema's field permissions once per schema --------

def _write_schema(base, permissions):
    import json
    (base / "schemas").mkdir(parents=True, exist_ok=True)
    (base / "schemas" / "claims.json").write_text(json.dumps({
        "name": "claims", "fields": [
            {"name": "id"}, {"name": "memo", "permissions": permissions},
            {"name": "owner_id"}]}))


def _settle():
    """Wait until a schema read now may be kept (_SCHEMA_CACHE_RACY_NS)."""
    import time
    import object_schemas
    time.sleep(object_schemas._SCHEMA_CACHE_RACY_NS / 1e9 + 0.03)


def test_redact_record_parses_once_per_schema_and_again_after_the_file_changes(
        tmp_path, monkeypatch):
    policy = object_permissions.PermissionPolicy()
    viewer = object_permissions.PermissionSubject(user_id="8", roles=("viewer",))
    owner = object_permissions.PermissionSubject(user_id="7")
    row = {"id": "c1", "memo": "m", "owner_id": "7"}
    parses = []
    real = object_field_permissions._parse_redaction_plan
    monkeypatch.setattr(object_field_permissions, "_parse_redaction_plan",
                        lambda schema: parses.append(1) or real(schema))

    def redact(subject):
        return object_field_permissions.redact_record(
            "claims", row, subject=subject, policy=policy, base_dir=tmp_path)

    _write_schema(tmp_path, {"role:viewer": "hidden"})
    _settle()
    redact(viewer)                      # this read is kept by the schema cache
    parses.clear()
    for _ in range(5):
        assert redact(viewer) == {"id": "c1", "owner_id": "7"}
        assert redact(owner) == row     # decided per subject and row, not cached
    assert parses == []

    # The file changes: the very next call decides by the new schema.
    _write_schema(tmp_path, {"owner": "hidden"})
    assert redact(viewer) == row
    assert redact(owner) == {"id": "c1", "owner_id": "7"}
    assert parses


def test_redact_record_refuses_a_malformed_schema_every_time(tmp_path):
    import pytest
    policy = object_permissions.PermissionPolicy()
    viewer = object_permissions.PermissionSubject(user_id="8")
    _write_schema(tmp_path, {"role:viewer": "sometimes"})
    _settle()
    for _ in range(3):
        with pytest.raises(ValueError, match="edit, read, or hidden"):
            object_field_permissions.redact_record(
                "claims", {"id": "c1", "memo": "m"}, subject=viewer, policy=policy,
                base_dir=tmp_path)
