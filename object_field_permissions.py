"""Schema-level field permissions for collection records.

Collection policy decides whether a subject can reach a row. Field permissions
refine that decision so generated forms and APIs can share the same
``edit/read/hidden`` contract.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

import object_permissions
import object_schemas
from object_versions import DEFAULT_DATA_DIR

EDIT = "edit"
READ = "read"
HIDDEN = "hidden"

_ACCESS_RANK = {
    HIDDEN: 0,
    READ: 1,
    EDIT: 2,
}
_EDIT_ALIASES = {"edit", "editable", "write", "writable", "update"}
_READ_ALIASES = {"read", "readonly", "read_only", "view", "visible"}
_HIDDEN_ALIASES = {"hidden", "hide", "deny", "denied", "none", "forbidden"}
_PRINCIPAL_PREFIXES = ("role:", "user:", "account:", "subscription:")
_SPECIAL_PRINCIPALS = {"public", "registered", "owner"}


def redact_record(
    collection: str,
    record: Mapping[str, Any],
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return ``record`` with schema-hidden fields removed."""
    constrained = _redaction_plan(collection, base_dir=base_dir, roots=roots)
    visible = dict(record)
    for name, entries, default in constrained:
        if _resolve_access(entries, default, subject=subject, policy=policy,
                           record=record) == HIDDEN:
            visible.pop(name, None)
    return visible


# (str(base_dir), collection) -> (the schema object the plan was parsed from,
# the plan or the ValueError parsing raised). There is no invalidation here:
# object_schemas.get_schema returns the SAME object for as long as the schema
# file has the stat it was read under and a new one after any change, so an
# entry is used only while `get_schema` still hands back the object it was
# built from. A schema that object_schemas does not cache (derived, or read
# inside its racy window) is a new object on every call and is parsed every
# time, as before.
_REDACTION_PLANS: dict[tuple[str, str], tuple[Any, Any]] = {}
_REDACTION_PLANS_MAX = 512


def _redaction_plan(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[tuple[str, list[tuple[str, str]], str | None]]:
    """(name, principal entries, default) for every schema field that
    declares permissions, in schema order: what ``redact_record`` asks about
    per row, parsed once per schema instead of once per row (a 1,000-row
    attention count parsed every field's permissions 1,000 times).

    Raises what parsing raised, every time, exactly as the per-row parse
    did: a schema with a malformed ``permissions`` redacts nothing and
    refuses (callers fail closed on ValueError)."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return []
    try:
        key = (str(base_dir), collection)
        entry = _REDACTION_PLANS.get(key)
    except TypeError:
        key, entry = None, None
    if entry is not None and entry[0] is schema:
        plan = entry[1]
    else:
        try:
            plan = _parse_redaction_plan(schema)
        except ValueError as exc:
            plan = exc
        if key is not None:
            if len(_REDACTION_PLANS) >= _REDACTION_PLANS_MAX:
                _REDACTION_PLANS.clear()
            _REDACTION_PLANS[key] = (schema, plan)
    if isinstance(plan, ValueError):
        raise ValueError(*plan.args)
    return plan


def _parse_redaction_plan(schema: Mapping[str, Any]) -> list[tuple[str, list[tuple[str, str]], str | None]]:
    fields = schema.get("fields", [])
    if not isinstance(fields, list):
        return []
    by_name = {
        field["name"]: field
        for field in fields
        if isinstance(field, Mapping) and isinstance(field.get("name"), str)
    }
    plan = []
    for name, field in by_name.items():
        entries, default = _permission_entries(
            field.get("permissions"), field_name=str(field.get("name", "")))
        if entries or default is not None:
            plan.append((name, entries, default))
    return plan


def _resolve_access(
    entries: list[tuple[str, str]],
    default: str | None,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: Mapping[str, Any] | None,
) -> str | None:
    """THE level of one schema field for ``subject``: every read redaction
    and write check comes here.

    legacy: the most restrictive level of the principals that match.
    dron-1 (owner decision A4): ``hidden`` if any of them says hidden,
    otherwise the HIGHEST, so holding one more role never takes edit away
    (an owner who is also an auditor of ``{"owner": "edit",
    "role:auditor": "read"}`` may edit). In both, ``default`` is the level
    for a subject no entry matches, not one more matching level: counting
    it for everybody would make ``{"edit": ["owner"], "default":
    "hidden"}`` hide the field from its owner."""
    # First, before any early answer: a mode this server does not decide
    # raises here for every field, never only for the ones with a match.
    dron_1 = object_permissions.decides_dron_1(policy)
    if not entries and default is None:
        return None
    matches = [
        access
        for principal, access in entries
        if object_permissions.principal_matches(principal, subject, policy, record=record)
    ]
    if matches:
        if dron_1:
            if HIDDEN in matches:
                return HIDDEN
            return max(matches, key=lambda access: _ACCESS_RANK[access])
        return min(matches, key=lambda access: _ACCESS_RANK[access])
    return default


def may_hide_a_field(
    collection: str,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> bool:
    """Could the schema hide ANY field of ``collection`` from ``subject`` in
    some row? The question for a number computed over whole rows with no
    viewer (object_attention.provider_shown_to): it may only reach someone
    ``redact_record`` would never take a field from.

    Fail closed, so True whenever it cannot be ruled out (the same answer
    under legacy and dron-1, where a matching ``hidden`` wins too): a field hidden
    from a principal the subject matches; hidden from ``owner`` (anyone can
    be a row's owner); hidden by ``default`` unless a principal the subject
    matches whatever the row (not ``owner``) grants read or edit; or a schema
    whose permissions cannot be read or parsed. No schema, or a schema with
    no field permissions, hides nothing.
    """
    try:
        constrained = _redaction_plan(collection, base_dir=base_dir, roots=roots)
        for _name, entries, default in constrained:
            granted = False
            for principal, access in entries:
                if principal == "owner":
                    if access == HIDDEN:
                        return True
                    continue
                if object_permissions.principal_matches(principal, subject, policy, record=None):
                    if access == HIDDEN:
                        return True
                    granted = True
            if default == HIDDEN and not granted:
                return True
    except Exception:  # noqa: BLE001 - unreadable or malformed: assume it hides
        return True
    return False


def denied_write_fields(
    collection: str,
    submitted_fields: Iterable[str],
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: Mapping[str, Any] | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    allow_id: bool = True,
    creating: bool = False,
    decisions: Iterable[object_permissions.PermissionDecision] = (),
) -> list[str]:
    """Return submitted schema fields that are not editable by ``subject``.

    ``decisions`` are the allowed write decisions the write was let through
    on (the create; the update on the stored row and on the changed row; an
    on_behalf grant). Under dron-1 (owner decision A3) their rule field
    lists bound the keys a write may send: a key one of them does not let
    through (object_permissions.rule_allows_field) is refused, whether or
    not the schema declares it. Under legacy they are not read: an allow
    rule's lists apply to reads only, as before.

    ``creating`` is True only for the write that creates the record. A
    field that declares ``"set_on_create": true`` may then be sent by a
    subject whose access to it is ``read``: whoever may create the record
    sets the value once, and from then on the field's permissions answer as
    they always did (object_schemas._normalize_set_on_create has the
    declaration and what is refused at load). Nothing else is lifted: a
    field hidden from the subject stays refused, a field without the flag
    is judged as on an update, and the flag must be exactly ``True``.
    The default is False so that a caller who does not say is held to the
    update rule.
    """
    submitted = list(submitted_fields)
    rule_denied: set[str] = set()
    if object_permissions.decides_dron_1(policy):
        decisions = tuple(decisions)
        rule_denied = {
            name for name in submitted
            if not (allow_id and name == "id")
            and not all(object_permissions.rule_allows_field(decision, name) for decision in decisions)
        }
    fields = _schema_field_map(collection, base_dir=base_dir, roots=roots)
    if not fields:
        return sorted(rule_denied)

    denied: list[str] = []
    for name in submitted:
        if allow_id and name == "id":
            continue
        if name in rule_denied:
            denied.append(name)
            continue
        field = fields.get(name)
        if field is None:
            continue
        access = field_access(field, subject=subject, policy=policy, record=record)
        if access is None or access == EDIT:
            continue
        if creating is True and access == READ and field.get("set_on_create") is True:
            continue
        denied.append(name)
    return sorted(denied)


def field_access(
    field: Mapping[str, Any],
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve one schema field's access for a subject.

    Missing permissions mean the field is not constrained by schema metadata.
    When multiple principals match, the most restrictive access wins under
    legacy; under dron-1 hidden wins, else the highest (_resolve_access).
    """
    permissions = field.get("permissions")
    entries, default = _permission_entries(permissions, field_name=str(field.get("name", "")))
    return _resolve_access(entries, default, subject=subject, policy=policy, record=record)


def _schema_field_map(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, Mapping[str, Any]]:
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return {}

    fields = schema.get("fields", [])
    if not isinstance(fields, list):
        return {}
    return {
        field["name"]: field
        for field in fields
        if isinstance(field, Mapping) and isinstance(field.get("name"), str)
    }


def permission_levels(permissions: Any, *, field_name: str) -> set[str]:
    """Every access level a field's `permissions` gives to anyone, its
    `default` included; ValueError when it cannot be read. For the load
    check of `set_on_create` (object_schemas._normalize_set_on_create)."""
    entries, default = _permission_entries(permissions, field_name=field_name)
    levels = {access for _principal, access in entries}
    if default is not None:
        levels.add(default)
    return levels


def permission_entries(permissions: Any, *, field_name: str) -> list[tuple[str, str]]:
    """(principal, access) for each entry of a field's `permissions`, as the
    engine reads it (a bare key is a role name); ValueError when it cannot
    be read. For reports (object_schemas.schema_warnings)."""
    return _permission_entries(permissions, field_name=field_name)[0]


def _permission_entries(
    permissions: Any,
    *,
    field_name: str,
) -> tuple[list[tuple[str, str]], str | None]:
    if permissions is None:
        return [], None
    if isinstance(permissions, str):
        return [], _normalize_access(permissions, field_name=field_name)
    if not isinstance(permissions, Mapping):
        raise ValueError(f"Schema field '{field_name}' permissions must be an object")

    entries: list[tuple[str, str]] = []
    default: str | None = None

    roles = permissions.get("roles")
    if isinstance(roles, Mapping):
        for role, access in roles.items():
            entries.append((_principal_from_key(str(role)), _access_from_value(access, field_name=field_name)))

    for key, value in permissions.items():
        if key == "roles":
            continue
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Schema field '{field_name}' has an invalid permission principal")
        normalized_key = key.strip()
        if normalized_key == "default":
            default = _access_from_value(value, field_name=field_name)
            continue
        if _access_key(normalized_key) is not None and isinstance(value, (list, tuple, set)):
            access = _access_key(normalized_key)
            assert access is not None
            for principal in value:
                if not isinstance(principal, str) or not principal.strip():
                    raise ValueError(
                        f"Schema field '{field_name}' has an invalid permission principal"
                    )
                entries.append((_principal_from_key(principal), access))
            continue
        entries.append((_principal_from_key(normalized_key), _access_from_value(value, field_name=field_name)))

    return entries, default


def _access_from_value(value: Any, *, field_name: str) -> str:
    if isinstance(value, str):
        return _normalize_access(value, field_name=field_name)
    if isinstance(value, Mapping):
        access = value.get("access", value.get("mode"))
        if isinstance(access, str):
            return _normalize_access(access, field_name=field_name)
    raise ValueError(f"Schema field '{field_name}' permission access must be edit, read, or hidden")


def _normalize_access(value: str, *, field_name: str) -> str:
    text = value.strip().lower().replace("-", "_")
    if text in _EDIT_ALIASES:
        return EDIT
    if text in _READ_ALIASES:
        return READ
    if text in _HIDDEN_ALIASES:
        return HIDDEN
    raise ValueError(f"Schema field '{field_name}' permission access must be edit, read, or hidden")


def access_level(value: str) -> str | None:
    """The level (edit, read or hidden) the engine reads a spelling as, or None.

    The engine accepts synonyms ("write", "readonly", "none"); DRON defines
    the three levels only, and a package install says which one to write."""
    return _access_key(value)


def _access_key(value: str) -> str | None:
    try:
        return _normalize_access(value, field_name="")
    except ValueError:
        return None


def _principal_from_key(value: str) -> str:
    principal = value.strip()
    lowered = principal.lower()
    if lowered in {"anonymous", "anon"}:
        return "public"
    if lowered in {"authenticated", "signed_in", "signed-in"}:
        return "registered"
    if lowered in _SPECIAL_PRINCIPALS or any(lowered.startswith(prefix) for prefix in _PRINCIPAL_PREFIXES):
        return principal
    return f"role:{principal}"
