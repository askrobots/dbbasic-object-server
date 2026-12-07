"""The difference in permission policy a restore would make.

A restore can put back an older permission policy: rules added since the
snapshot to close a hole disappear, a user given a role since keeps it or
loses it, a field hidden since becomes editable again. Nobody should apply
that without seeing it. This module computes, for a runtime backup and a
live data directory, what the restore would change in who may do what:

- ``data/permissions/policy.json``: access mode, rule combining, admin
  roles, user roles, role metadata and the rules (added, removed, changed,
  reordered). A
  missing file is the server's default policy, exactly as load_policy
  reads it, because a package restore prunes a policy the snapshot did
  not have.
- the field permissions declared in ``data/schemas/*.json``.

Every change is classified by what it does, read from the live state to the
snapshot's: ``loosens`` (someone may do something they may not do now),
``tightens``, or ``neutral`` (labels, reasons). When a change cannot be
proven to tighten it is counted as loosening: a row filter that changed,
a validity window that moved, a reordering of rules. A restore that loosens
is called out separately by every caller.

Fail closed: a policy or schema that cannot be read or parsed, on either
side, raises PolicyDiffError, and callers refuse the restore. Nothing here
writes.
"""
from __future__ import annotations

import hashlib
import json
import tarfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

import object_field_permissions
import object_permission_store
import object_permissions

POLICY_MEMBER = "data/permissions/policy.json"
SCHEMAS_PREFIX = "data/schemas/"

LOOSENS = "loosens"
TIGHTENS = "tightens"
NEUTRAL = "neutral"

_ACCESS_RANK = {"hidden": 0, "read": 1, "edit": 2}
_UNCONSTRAINED = "edit"
_DEFAULT_KEY = "(anyone else)"


class PolicyDiffError(Exception):
    """The policy difference cannot be computed; the restore must be refused."""


# --- reading both sides ---------------------------------------------------------


def restore_policy_diff(
    backup_path: Path | str,
    data_dir: Path | str,
    *,
    select: Sequence[str] | None = None,
    prune: bool = True,
) -> dict[str, Any]:
    """What restoring ``backup_path`` over ``data_dir`` changes in policy.

    ``select`` (archive-relative selectors, as restore_runtime_backup takes
    them) limits the comparison to the members a scoped restore writes;
    None compares everything a whole restore writes. ``prune`` says whether
    the restore removes what the snapshot does not have (a package restore
    does); without it a policy or schema missing from the archive stays.
    """
    try:
        snapshot_policy_raw, snapshot_schemas_raw = _archive_policy_sources(backup_path)
        live_policy_raw, live_schemas_raw = _live_policy_sources(Path(data_dir))
    except (OSError, tarfile.TarError, UnicodeDecodeError) as exc:
        raise PolicyDiffError(f"cannot read the policy to compare: {exc}") from exc

    def selected(name: str) -> bool:
        if select is None:
            return True
        return any(
            name == s.strip("/") or name.startswith(s.strip("/") + "/") for s in select
        )

    if not selected(POLICY_MEMBER) or (snapshot_policy_raw is None and not prune):
        snapshot_policy_raw = live_policy_raw
    schema_names = set(snapshot_schemas_raw) | set(live_schemas_raw)
    for name in schema_names:
        kept = name not in snapshot_schemas_raw and not prune
        if kept or not selected(f"{SCHEMAS_PREFIX}{name}.json"):
            if name in live_schemas_raw:
                snapshot_schemas_raw[name] = live_schemas_raw[name]
            else:
                snapshot_schemas_raw.pop(name, None)

    current = _parse_policy(live_policy_raw, where="the live policy")
    snapshot = _parse_policy(snapshot_policy_raw, where="the snapshot's policy")
    current_fields = _field_permissions(live_schemas_raw, where="live")
    snapshot_fields = _field_permissions(snapshot_schemas_raw, where="snapshot")
    diff = compute_policy_diff(current, snapshot, current_fields, snapshot_fields)
    for change in diff["changes"]:
        if change["kind"] == "combining" and change["after"] == object_permissions.COMBINING_DRON_1:
            # What owners lose (combining_switch_report), measured on the
            # live rows with the snapshot's rules: the same report a PUT
            # switching the mode is confirmed against.
            change["owners_lose"] = owner_fallback_losses(
                object_permissions.policy_from_dict(snapshot), data_dir)
    # A restore puts a stored file back; it is not refused for DRON mistakes
    # (a box reads its own files as it always did), but the preview says
    # which the restored file holds and what the engine will do with each,
    # because the comparison above sees only the engine's reading of it.
    diff["findings"] = _snapshot_findings(snapshot_policy_raw)
    return diff


def _snapshot_findings(raw: str | None) -> list[dict[str, Any]]:
    if raw is None:
        return []
    try:
        return object_permissions.stored_policy_findings(json.loads(raw))
    except ValueError:  # _parse_policy has already refused anything worse
        return []


def _archive_policy_sources(backup_path: Path | str) -> tuple[str | None, dict[str, str]]:
    policy: str | None = None
    schemas: dict[str, str] = {}
    with tarfile.open(backup_path, "r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            name = member.name
            if name == POLICY_MEMBER:
                policy = _member_text(archive, member)
            elif _schema_member_name(name) is not None:
                schemas[_schema_member_name(name)] = _member_text(archive, member)
    return policy, schemas


def _member_text(archive: tarfile.TarFile, member: tarfile.TarInfo) -> str:
    extracted = archive.extractfile(member)
    if extracted is None:
        raise PolicyDiffError(f"cannot read archive member: {member.name}")
    return extracted.read().decode("utf-8")


def _schema_member_name(name: str) -> str | None:
    parts = PurePosixPath(name).parts
    if len(parts) == 3 and parts[:2] == ("data", "schemas") and parts[2].endswith(".json"):
        return parts[2][: -len(".json")]
    return None


def _live_policy_sources(data_dir: Path) -> tuple[str | None, dict[str, str]]:
    policy_file = object_permission_store.policy_path(data_dir)
    # Read as load_policy reads it: through a link, absent means default.
    policy = policy_file.read_text() if policy_file.exists() else None
    schemas: dict[str, str] = {}
    schemas_dir = data_dir / "schemas"
    if schemas_dir.is_dir():
        for path in sorted(schemas_dir.glob("*.json")):
            if path.is_file():
                schemas[path.stem] = path.read_text()
    return policy, schemas


def _parse_policy(raw: str | None, *, where: str) -> dict[str, Any]:
    if raw is None:
        return object_permissions.policy_to_dict(object_permission_store.DEFAULT_POLICY)
    try:
        payload = json.loads(raw)
        policy = object_permissions.policy_from_dict(payload)
    except Exception as exc:  # fail closed: anything unreadable refuses the restore
        raise PolicyDiffError(f"{where} cannot be read: {exc}") from exc
    return object_permissions.policy_to_dict(policy)


def _field_permissions(
    schemas: Mapping[str, str], *, where: str
) -> dict[tuple[str, str], tuple[dict[str, str], str | None] | None]:
    """{(collection, field): (per-principal access, default) or None}.

    None is a field with no permissions (unconstrained); a field in no
    schema is absent from the map and reads the same.
    """
    result: dict[tuple[str, str], tuple[dict[str, str], str | None] | None] = {}
    for collection, raw in schemas.items():
        try:
            schema = json.loads(raw)
        except ValueError as exc:
            raise PolicyDiffError(f"{where} schema {collection} cannot be read: {exc}") from exc
        fields = schema.get("fields", []) if isinstance(schema, Mapping) else []
        if not isinstance(fields, list):
            continue
        for field in fields:
            if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
                continue
            permissions = field.get("permissions")
            if permissions is None:
                result[(collection, field["name"])] = None
                continue
            try:
                entries, default = object_field_permissions._permission_entries(
                    permissions, field_name=field["name"]
                )
            except Exception as exc:  # fail closed
                raise PolicyDiffError(
                    f"{where} schema {collection} field {field['name']}: {exc}"
                ) from exc
            by_principal: dict[str, str] = {}
            for principal, access in entries:
                held = by_principal.get(principal)
                if held is None or _ACCESS_RANK[access] < _ACCESS_RANK[held]:
                    by_principal[principal] = access
            result[(collection, field["name"])] = (by_principal, default)
    return result


# --- the difference -------------------------------------------------------------


def compute_policy_diff(
    current: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    current_fields: Mapping[tuple[str, str], Any] | None = None,
    snapshot_fields: Mapping[tuple[str, str], Any] | None = None,
) -> dict[str, Any]:
    """The changes from ``current`` to ``snapshot`` (policy_to_dict shapes)."""
    changes: list[dict[str, Any]] = []

    if current["access_mode"] != snapshot["access_mode"]:
        to_mode = snapshot["access_mode"]
        changes.append(_change(
            "access_mode",
            TIGHTENS if to_mode == "role_based" else LOOSENS,
            f"access mode {current['access_mode']} -> {to_mode}",
            before=current["access_mode"], after=to_mode,
        ))

    # How the rules combine (object_permissions.combining_mode). Every change
    # of mode counts as loosening, whichever way it goes: a mode decides how
    # every rule is read, so no direction can be proven only to narrow
    # (dron-1 both widens field lists and removes the owner fallback, and
    # going back to legacy gives the fallback back).
    before_mode = current.get("combining") or object_permissions.COMBINING_LEGACY
    after_mode = snapshot.get("combining") or object_permissions.COMBINING_LEGACY
    if before_mode != after_mode:
        text = f"rule combining {before_mode} -> {after_mode} (changes how every rule is read)"
        text += ("; the owner fallback is removed: owners keep only what a rule grants"
                 if after_mode == object_permissions.COMBINING_DRON_1
                 else "; the owner fallback returns")
        extra: dict[str, Any] = {}
        if after_mode == object_permissions.COMBINING_DRON_1:
            # Under dron-1 an allow's field lists also bound the keys a
            # create or update may send (docs/permissions-model.md, "dron-1:
            # field lists and field levels"); under legacy they bind reads
            # only. Name the rules that will start refusing writes.
            limited = [describe_rule(rule) for rule in snapshot.get("rules", ())
                       if _limits_write_keys_under_dron_1(rule)]
            if limited:
                text += (f"; {len(limited)} allow rule{'s' if len(limited) != 1 else ''} with a field "
                         "list will also refuse a create or update sending a key outside it")
                extra["write_limiting_rules"] = limited
        changes.append(_change(
            "combining", LOOSENS, text,
            before=before_mode, after=after_mode, **extra,
        ))

    for role in sorted(set(snapshot["admin_roles"]) - set(current["admin_roles"])):
        changes.append(_change("admin_role_added", LOOSENS,
                               f"role {role} becomes an admin role (bypasses every rule)",
                               after=role))
    for role in sorted(set(current["admin_roles"]) - set(snapshot["admin_roles"])):
        changes.append(_change("admin_role_removed", TIGHTENS,
                               f"role {role} is no longer an admin role", before=role))

    users = sorted(set(current["user_roles"]) | set(snapshot["user_roles"]))
    for user in users:
        now = set(current["user_roles"].get(user, ()))
        then = set(snapshot["user_roles"].get(user, ()))
        for role in sorted(then - now):
            changes.append(_change("user_role_added", LOOSENS,
                                   f"user {user} gets role {role}", user_id=user, after=role))
        for role in sorted(now - then):
            changes.append(_change("user_role_removed", TIGHTENS,
                                   f"user {user} loses role {role}", user_id=user, before=role))

    for role in sorted(set(current["roles"]) | set(snapshot["roles"])):
        before, after = current["roles"].get(role), snapshot["roles"].get(role)
        if before == after:
            continue
        kind = "role_added" if before is None else "role_removed" if after is None else "role_changed"
        changes.append(_change(kind, NEUTRAL, f"role {role} metadata {kind.split('_')[1]}",
                               before=before, after=after))

    changes.extend(_rule_changes(list(current["rules"]), list(snapshot["rules"])))
    changes.extend(_field_changes(current_fields or {}, snapshot_fields or {}))

    loosens = [c for c in changes if c["effect"] == LOOSENS]
    return {
        "changed": bool(changes),
        "loosens": bool(loosens),
        "counts": {
            LOOSENS: len(loosens),
            TIGHTENS: sum(1 for c in changes if c["effect"] == TIGHTENS),
            NEUTRAL: sum(1 for c in changes if c["effect"] == NEUTRAL),
        },
        "changes": changes,
    }


def _limits_write_keys_under_dron_1(rule: Mapping[str, Any]) -> bool:
    """A rule_to_dict allow covering create or update with ``fields`` or
    ``denied_fields``: under legacy its lists bind reads only, under dron-1
    they also bound the keys such a write may send."""
    actions = set(rule.get("actions") or ())
    return (rule.get("effect") == "allow"
            and bool(actions & {"create", "update", "*"})
            and (rule.get("fields") is not None or bool(rule.get("denied_fields"))))


def _change(kind: str, effect: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "effect": effect, "text": text, **extra}


def _canonical(rule: Mapping[str, Any]) -> str:
    return json.dumps(rule, sort_keys=True, separators=(",", ":"))


def _rule_key(rule: Mapping[str, Any]) -> tuple:
    return (rule["effect"], rule["principal"], rule.get("collection"), rule.get("object_id"))


def _rule_changes(current: list[dict[str, Any]], snapshot: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Rules present on both sides, matched exactly (as a multiset).
    remaining_snapshot = [_canonical(r) for r in snapshot]
    common_current: list[str] = []
    only_current: list[dict[str, Any]] = []
    for rule in current:
        canonical = _canonical(rule)
        if canonical in remaining_snapshot:
            remaining_snapshot.remove(canonical)
            common_current.append(canonical)
        else:
            only_current.append(rule)
    only_snapshot = [json.loads(c) for c in remaining_snapshot]

    changes: list[dict[str, Any]] = []
    # Same who/what/where on both sides, exactly one each: a changed rule.
    paired: set[int] = set()
    for i, before in enumerate(only_current):
        same_current = [r for r in only_current if _rule_key(r) == _rule_key(before)]
        same_snapshot = [j for j, r in enumerate(only_snapshot) if _rule_key(r) == _rule_key(before)]
        if len(same_current) == 1 and len(same_snapshot) == 1:
            after = only_snapshot[same_snapshot[0]]
            paired.add(same_snapshot[0])
            effect = _rule_change_effect(before, after)
            changes.append(_change(
                "rule_changed", effect,
                f"{describe_rule(before)}  ->  {describe_rule(after)}",
                before=before, after=after,
            ))
        else:
            # Removing a deny or a require (a restrictive rule) can only
            # let more through; removing an allow can only let less.
            changes.append(_change(
                "rule_removed", TIGHTENS if before["effect"] == "allow" else LOOSENS,
                describe_rule(before), before=before,
            ))
    for j, after in enumerate(only_snapshot):
        if j in paired:
            continue
        changes.append(_change(
            "rule_added", LOOSENS if after["effect"] == "allow" else TIGHTENS,
            describe_rule(after), after=after,
        ))

    # The rules kept on both sides, in a different order: the engine takes
    # the first allow that matches, so order can decide which row filter
    # applies.
    snapshot_common_order = [
        c for c in (_canonical(r) for r in snapshot) if c in common_current
    ]
    if _dedupe_order(common_current) != _dedupe_order(snapshot_common_order):
        changes.append(_change("rules_reordered", LOOSENS,
                               "rules kept on both sides are in a different order"))
    return changes


def _dedupe_order(items: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def _rule_change_effect(before: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    """What changing ``before`` into ``after`` does; LOOSENS unless provably not."""
    differs = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    if differs <= {"reason", "package"}:
        return NEUTRAL
    actions_before, actions_after = set(before["actions"]), set(after["actions"])
    if before["effect"] == "allow":
        loosens = (
            not _actions_within(actions_after, actions_before)
            or before.get("row_filter") != after.get("row_filter")
            or before.get("valid_from") != after.get("valid_from")
            or before.get("expires_at") != after.get("expires_at")
            or (bool(after.get("on_behalf")) and not bool(before.get("on_behalf")))
            or not _fields_within(after.get("fields"), before.get("fields"))
            or not set(before.get("denied_fields", ())) <= set(after.get("denied_fields", ()))
        )
    else:
        # A deny or a require: it refuses, so covering fewer actions, or any
        # change to which rows it judges (a require's filter is what every
        # row must match: widening it, or changing it at all, cannot be
        # proven to narrow), or to when it applies, may let more through.
        loosens = (
            not _actions_within(actions_before, actions_after)
            or before.get("row_filter") != after.get("row_filter")
            or before.get("valid_from") != after.get("valid_from")
            or before.get("expires_at") != after.get("expires_at")
        )
    return LOOSENS if loosens else TIGHTENS


def _actions_within(inner: set[str], outer: set[str]) -> bool:
    return "*" in outer or ("*" not in inner and inner <= outer)


def _fields_within(inner: Any, outer: Any) -> bool:
    if outer is None:  # all fields
        return True
    if inner is None:
        return False
    return set(inner) <= set(outer)


def _field_changes(
    current: Mapping[tuple[str, str], Any],
    snapshot: Mapping[tuple[str, str], Any],
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for key in sorted(set(current) | set(snapshot)):
        before, after = current.get(key), snapshot.get(key)
        if before == after:
            continue
        principals = set()
        for side in (before, after):
            if side is not None:
                principals.update(side[0])
        loosens = any(
            _ACCESS_RANK[_effective(after, p)] > _ACCESS_RANK[_effective(before, p)]
            for p in [*sorted(principals), None]
        )
        collection, field = key
        changes.append(_change(
            "field_permissions", LOOSENS if loosens else TIGHTENS,
            f"field {collection}.{field}: {_describe_field(before)} -> {_describe_field(after)}",
            collection=collection, field=field,
            before=_field_payload(before), after=_field_payload(after),
        ))
    return changes


def _effective(side: Any, principal: str | None) -> str:
    if side is None:
        return _UNCONSTRAINED
    entries, default = side
    if principal is not None and principal in entries:
        return entries[principal]
    if default is not None:
        return default
    return _UNCONSTRAINED


def _describe_field(side: Any) -> str:
    if side is None:
        return "unrestricted"
    entries, default = side
    parts = [f"{p}={a}" for p, a in sorted(entries.items())]
    if default is not None:
        parts.append(f"default={default}")
    return ", ".join(parts) or "unrestricted"


def _field_payload(side: Any) -> dict[str, Any] | None:
    if side is None:
        return None
    entries, default = side
    return {"principals": dict(sorted(entries.items())), "default": default}


def describe_rule(rule: Mapping[str, Any]) -> str:
    """One readable line for a rule_to_dict rule."""
    where = (
        f"collection {rule['collection']}" if rule.get("collection")
        else f"object {rule['object_id']}" if rule.get("object_id")
        else "EVERY object and collection"
    )
    if rule.get("collection") and rule.get("object_id"):
        where = f"collection {rule['collection']} object {rule['object_id']}"
    text = f"{rule['effect']} {rule['principal']} {','.join(rule['actions']) or 'nothing'} on {where}"
    extras = []
    if rule.get("row_filter"):
        extras.append(f"rows {json.dumps(rule['row_filter'], sort_keys=True)}")
    if rule.get("fields") is not None:
        extras.append(f"fields {','.join(rule['fields'])}")
    if rule.get("denied_fields"):
        extras.append(f"not fields {','.join(rule['denied_fields'])}")
    if rule.get("valid_from"):
        extras.append(f"from {rule['valid_from']}")
    if rule.get("expires_at"):
        extras.append(f"until {rule['expires_at']}")
    if rule.get("on_behalf"):
        extras.append("on behalf of others")
    if rule.get("package"):
        extras.append(f"package {rule['package']}")
    return text + (f" ({'; '.join(extras)})" if extras else "")


# --- confirming what was seen ---------------------------------------------------


def policy_diff_hash(diff: Mapping[str, Any], **binding: Any) -> str:
    """A digest of a difference (and what it is about), for a two-step apply.

    The operator previews, sees the difference, and sends back this digest;
    the apply recomputes it and refuses on any mismatch, so what is applied
    is what was seen.
    """
    payload = json.dumps(
        {"binding": binding, "changes": diff.get("changes", [])},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def format_policy_diff(diff: Mapping[str, Any]) -> str:
    """The difference as text for a terminal, loosening first and marked."""
    findings = _format_findings(diff.get("findings") or [])
    if not diff.get("changed"):
        return "\n".join(["Policy difference: none (the restore does not change who may do what)."]
                         + findings)
    counts = diff["counts"]
    lines = [
        "Policy difference (now -> after the restore): "
        f"{counts[LOOSENS]} loosen, {counts[TIGHTENS]} tighten, {counts[NEUTRAL]} other.",
    ]
    if diff.get("loosens"):
        lines.append("WARNING: this restore LOOSENS permissions: someone may do something "
                     "they may not do now.")
    marks = {"rule_added": "+", "rule_removed": "-", "rule_changed": "~"}
    for effect, title in ((LOOSENS, "Loosens"), (TIGHTENS, "Tightens"), (NEUTRAL, "Other")):
        items = [c for c in diff["changes"] if c["effect"] == effect]
        if not items:
            continue
        lines.append(f"{title}:")
        for change in items:
            mark = marks.get(change["kind"], "*")
            label = change["kind"].replace("_", " ")
            lines.append(f"  {mark} [{label}] {change['text']}")
    return "\n".join(lines + findings)


def _format_findings(findings: Sequence[Mapping[str, Any]]) -> list[str]:
    if not findings:
        return []
    lines = [f"The restored policy file has {len(findings)} DRON mistake(s) the engine reads "
             "loosely (a save would refuse them; the restore keeps them as written):"]
    for finding in findings:
        mark = "!" if finding.get("serious") else "*"
        lines.append(f"  {mark} {object_permissions.finding_text(finding)}")
    return lines


# --- switching how the rules combine (DRON A1 + A5) ------------------------------
#
# THE PROBLEM. dron-1 takes the owner fallback away (A5): whoever a row's
# owner_id, user_id or created_by names stops getting read, update and
# delete from the engine's last step, and keeps only what a rule grants.
# The owner's decision A1 is that "the operator confirms a report before
# switching". A restore that changes the mode was already a loosening that
# needs a confirmed hash (compute_policy_diff, "combining"); a PUT of the
# policy could switch with nothing shown at all.
#
# THE ANSWER. combining_switch_report says, for a switch either way, what
# changes; for a switch to dron-1 it names what each owner LOSES, per
# collection and action, measured on the box's own rows: a row is counted
# when its owner may do the action under legacy and may not under dron-1
# with the same rules. Nothing else differs between the two for a row
# (field lists change what is shown, not whether), so every such row is a
# grant the fallback made and no rule replaces. object_permission_store.
# replace_policy refuses the switch until the save carries this report's
# hash (combining_report_hash), as a restore carries its diff's.
#
# WHAT IT CANNOT SEE, said in the report: each owner is judged with the
# roles the policy file gives them, not roles a sign-in adds (which could
# only grant or deny the same either way, so a loss may be over-counted,
# never missed, on the rows read); a collection is read up to
# COMBINING_REPORT_ROW_LIMIT rows; and user objects (u_<id>_...) are not
# counted -- their owners lose the fallback's grant on them too, which an
# `owner` rule naming no resource, for the object-only actions, gives back
# (docs/permissions-model.md, "no implicit owner fallback").

COMBINING_REPORT_ROW_LIMIT = 2000
_LOSS_ACTIONS = (object_permissions.READ, object_permissions.UPDATE, object_permissions.DELETE)


def owner_fallback_losses(
    policy: object_permissions.PermissionPolicy,
    data_dir: Path | str,
    *,
    row_limit: int = COMBINING_REPORT_ROW_LIMIT,
) -> dict[str, Any]:
    """What owners lose if ``policy``'s rules are decided under dron-1
    rather than legacy, on the rows ``data_dir`` holds now.

    ``losses``: one entry per (collection, action) with the number of rows
    and of distinct owners losing it. ``suggested_rules``: per collection,
    the `owner` rule that would give the lost actions back (a proposal: a
    package that refuses its owners on purpose wants none). ``truncated``:
    collections read only up to ``row_limit`` rows."""
    import object_records  # here, not at import: object_records is heavy, and only this reads rows

    legacy = replace(policy, combining=None)
    dron_1 = replace(policy, combining=object_permissions.COMBINING_DRON_1)
    now = datetime.now(timezone.utc)
    losses: list[dict[str, Any]] = []
    truncated: list[str] = []
    checked = 0
    schemas_dir = Path(data_dir) / "schemas"
    names = sorted(path.stem for path in schemas_dir.glob("*.json")) if schemas_dir.is_dir() else []
    for name in names:
        try:
            schema = json.loads((schemas_dir / f"{name}.json").read_text())
            fields = {f.get("name") for f in schema.get("fields", []) if isinstance(f, Mapping)}
        except (OSError, ValueError, AttributeError):
            continue
        if not fields & set(object_permissions.OWNER_KEYS):
            continue
        try:
            rows, more = object_records.read_collection_records_head(name, row_limit, base_dir=data_dir)
        except Exception:  # noqa: BLE001 - no rows yet, or unreadable: nothing to count
            continue
        if more:
            truncated.append(name)
        lost: dict[str, tuple[int, set[str]]] = {}
        for row in rows:
            owners = {str(row[key]) for key in object_permissions.OWNER_KEYS if row.get(key)}
            for user_id in sorted(owners):
                subject = object_permissions.PermissionSubject(user_id=user_id)
                for action in _LOSS_ACTIONS:
                    checked += 1
                    if not object_permissions.check_permission(
                            subject, action, policy=legacy, collection=name, record=row, now=now).allowed:
                        continue
                    if object_permissions.check_permission(
                            subject, action, policy=dron_1, collection=name, record=row, now=now).allowed:
                        continue
                    count, who = lost.get(action, (0, set()))
                    who.add(user_id)
                    lost[action] = (count + 1, who)
        for action in _LOSS_ACTIONS:
            if action in lost:
                losses.append({"collection": name, "action": action,
                               "rows": lost[action][0], "owners": len(lost[action][1])})
    suggested: dict[str, list[str]] = {}
    for loss in losses:
        suggested.setdefault(loss["collection"], []).append(loss["action"])
    return {
        "losses": losses,
        "suggested_rules": [
            {"effect": "allow", "principal": "owner", "actions": actions, "collection": collection,
             "reason": "owners keep what the legacy owner fallback gave them on their own rows"}
            for collection, actions in sorted(suggested.items())
        ],
        "truncated": truncated,
        "checks": checked,
    }


_TO_DRON_1_TEXT = (
    "Switching to dron-1: the owner fallback is removed, so an owner gets only what a rule grants "
    "(an `owner` rule, or a rule filtered on an owner key); allow rules' field lists combine by union "
    "and also bound the keys a create or update may send; a schema field's level is the highest "
    "matching one unless one says hidden. `losses` names, per collection and action, the rows whose "
    "owners may do it today and may not after the switch.")
_TO_LEGACY_TEXT = (
    "Switching to legacy: the owner fallback returns, so whoever a row's owner_id, user_id or "
    "created_by names may read, update and delete it (and act on their own u_<id>_ objects) "
    "whenever no rule matches and no owner_fallback deny switches it off; the first matching allow's "
    "field lists are the decision's again; a schema field's level is the most restrictive matching one.")
_JUDGED_WITH = (
    "Each owner is judged with the roles the policy file gives them, not roles a sign-in adds, so a "
    "loss may be over-counted, never missed, on the rows read.")
_USER_OBJECTS_LOST = (
    " User objects (u_<id>_...) are not counted: their owners lose the fallback's grant on them too; "
    "an `owner` rule naming no resource for the object actions (execute, source, state, logs, files, "
    "versions, share) gives those back.")
_USER_OBJECTS_KEPT = (
    " User objects (u_<id>_...) are not counted: under access_mode private their owners keep them, "
    "because the access mode grants an owner their own objects, not the fallback.")


def combining_switch_report(
    stored_payload: Any,
    incoming: object_permissions.PermissionPolicy,
    data_dir: Path | str,
) -> dict[str, Any] | None:
    """The report an operator confirms before a save changes the policy's
    combining mode, or None when the mode does not change.

    ``stored_payload`` is the policy file as JSON (None when there is none
    or it cannot be read: the default policy, legacy). A stored mode this
    server does not know reads as legacy here; such a file is unreadable
    anyway (503) until a save replaces it."""
    stored_mode = stored_payload.get("combining") if isinstance(stored_payload, Mapping) else None
    before = stored_mode if stored_mode in object_permissions.COMBINING_MODES else object_permissions.COMBINING_LEGACY
    after = object_permissions.combining_mode(incoming)
    if before == after:
        return None
    report: dict[str, Any] = {"from": before, "to": after}
    if after == object_permissions.COMBINING_DRON_1:
        report["owner_fallback"] = "removed"
        report["text"] = _TO_DRON_1_TEXT
        report.update(owner_fallback_losses(incoming, data_dir))
        report["judged_with"] = _JUDGED_WITH + (
            _USER_OBJECTS_KEPT if incoming.access_mode == "private" else _USER_OBJECTS_LOST)
        report["write_limiting_rules"] = [
            describe_rule(rule) for rule in object_permissions.policy_to_dict(incoming)["rules"]
            if _limits_write_keys_under_dron_1(rule)]
    else:
        report["owner_fallback"] = "restored"
        report["text"] = _TO_LEGACY_TEXT
    return report


def combining_report_hash(
    report: Mapping[str, Any],
    policy: object_permissions.PermissionPolicy,
) -> str:
    """The digest a save sends back to confirm ``report`` for ``policy``
    (sha256 over the canonical JSON of both): a report that changed since it
    was shown -- new rows -- has another digest, and so does any other
    policy, whatever its report says. The policy is bound as it will be
    saved (object_permissions.policy_to_dict: rules, access mode, combining,
    roles, everything), so a hash shown for policy A never saves policy B
    (security review of A5, LOW-2: two policies with the same report, or
    with reports that happen to match, shared a hash)."""
    payload = json.dumps({"report": report, "policy": object_permissions.policy_to_dict(policy)},
                         sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def format_combining_report(report: Mapping[str, Any]) -> str:
    """The report as text for a terminal or an error message."""
    lines = [f"Rule combining {report['from']} -> {report['to']}. {report['text']}"]
    for loss in report.get("losses") or []:
        lines.append(f"  - {loss['collection']}: {loss['action']} lost on {loss['rows']} row(s) "
                     f"of {loss['owners']} owner(s)")
    if report.get("truncated"):
        lines.append(f"  (read up to {COMBINING_REPORT_ROW_LIMIT} rows of: {', '.join(report['truncated'])})")
    for rule in report.get("write_limiting_rules") or []:
        lines.append(f"  * will also limit writes: {rule}")
    if report.get("judged_with"):
        lines.append(report["judged_with"])
    return "\n".join(lines)
