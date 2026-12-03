"""12 notify -- turn record-change events into notifications, declaratively.

A `notify_rules` row (app-notify) declares an event pattern, an optional flat
match, a recipient rule, and channels; this module turns ONE record-change
entry into the notification writes it implies. The engine is driven by the
daemon (object_daemon.process_notifications) polling the record-change log
(object_record_changes) rather than the synchronous HANDLES dispatch the spec
sketches -- HANDLES is gated behind DBBASIC_ENABLE_EVENT_HANDLERS (off in
prod) and we deliberately don't rewrite installed objects to track dynamic
event sets (see plan/vocabulary/61 removal + memory no-runtime-object-rewriting).
Polling the change log instead makes notify work with no event-handler
dependency, at-least-once (the same delivery bar 01/12 accept), reading the
same before/after/changed_fields/actor the change entry already carries.

Two channels ship: `in_app` (append a `notifications` row, which the nav bell +
realtime already render) and `email` (enqueue into the GENERIC 01 outbox --
object_email -- so notify depends only on the open adapter, never a mail
package). This module stays side-effect-free: it names WHO and WHAT per channel
(`notifications_for_change`, `email_intents_for_change`); the daemon performs
the writes and the address lookup + enqueue. Digest batching still waits.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

import object_access
import object_feature_flags
import object_identity

NOTIFY_RULES_COLLECTION = "notify_rules"
NOTIFICATIONS_COLLECTION = "notifications"
FEATURE_FLAGS_COLLECTION = "feature_flags"
NOTIFY_ENABLED_FLAG = "notify_enabled"
DEFAULT_ACTOR = "daemon:notify"

_ACTIONS = frozenset({"created", "updated", "deleted"})
# A record-change entry stores the action in present tense (create/update/
# delete, object_record_changes); the event grammar (and object_handlers'
# event_name) uses the -ed event suffix. Map one to the other before matching.
_CHANGE_TO_EVENT = {"create": "created", "update": "updated", "delete": "deleted"}


def _event_action(change: Mapping[str, Any]) -> str:
    raw = str(change.get("action") or "")
    return _CHANGE_TO_EVENT.get(raw, raw)


def _json_field(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _truthy(value: Any, *, default: bool) -> bool:
    if value in (None, ""):
        return default
    return str(value).strip().lower() not in {"off", "false", "0", "no"}


def notify_pass_enabled(*, base_dir: Any) -> bool:
    """Block-wide kill switch, `<block>_enabled` convention -- a feature_flags
    row named `notify_enabled`. Default ON (brownout lever, not an adoption
    gate; with zero rules it does nothing anyway). Mirrors
    object_rollups.rollup_pass_enabled exactly."""
    return object_feature_flags.kill_switch_on(NOTIFY_ENABLED_FLAG, base_dir=base_dir)


def event_pattern_matches(pattern: str, collection: str, action: str) -> bool:
    """`<collection>.record.<action>` with `*` allowed in the collection or
    action segment (the spec's grammar). Anything malformed never matches."""
    parts = str(pattern or "").split(".")
    if len(parts) != 3 or parts[1] != "record":
        return False
    coll_pat, _, act_pat = parts
    if action not in _ACTIONS:
        return False
    coll_ok = coll_pat == "*" or coll_pat == collection
    act_ok = act_pat == "*" or act_pat == action
    return coll_ok and act_ok


def watched_collections(rules: Iterable[Mapping[str, str]], known: Iterable[str]) -> set[str]:
    """The set of collections any enabled rule's event_pattern could fire on --
    a specific collection, or (for a `*` collection pattern) every known one.
    Lets the daemon poll only the change logs that matter."""
    known = set(known)
    watched: set[str] = set()
    for rule in rules:
        parts = str(rule.get("event_pattern") or "").split(".")
        if len(parts) != 3 or parts[1] != "record":
            continue
        watched |= known if parts[0] == "*" else {parts[0]}
    return watched


def _record_for(change: Mapping[str, Any]) -> dict[str, Any]:
    """The record state a `match`/template/recipient reads: `after` for
    created/updated, `before` for deleted (the row is already gone)."""
    if _event_action(change) == "deleted":
        return dict(change.get("before") or {})
    return dict(change.get("after") or {})


def _match_ok(rule: Mapping[str, Any], change: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """Flat {field: value} equality, ANDed. On an UPDATE the condition is
    restricted to fields the write actually CHANGED (change.changed_fields) --
    so "notify when status becomes assigned" fires once on the transition, not
    on every later edit that still happens to satisfy status == assigned."""
    conditions = _json_field(rule.get("match"), {})
    if not isinstance(conditions, dict) or not conditions:
        return True
    changed = set(change.get("changed_fields") or [])
    is_update = _event_action(change) == "updated"
    for field, want in conditions.items():
        if is_update and field not in changed:
            return False
        if str(record.get(field, "")) != str(want):
            return False
    return True


def resolve_recipients(rule: Mapping[str, Any], record: Mapping[str, Any], *, base_dir: Any) -> list[str]:
    """The four recipient modes: owner / field / users / role. A resolved
    value that isn't a usable user id (empty/unknown) is silently skipped."""
    spec = _json_field(rule.get("recipients"), {})
    if not isinstance(spec, dict):
        return []
    mode = spec.get("mode")
    out: list[str] = []
    if mode == "owner":
        out = [record.get(spec.get("owner_field") or "owner_id") or ""]
    elif mode == "field":
        out = [record.get(spec.get("field") or "") or ""]
    elif mode == "users":
        ids = spec.get("user_ids")
        out = [str(u) for u in ids] if isinstance(ids, list) else []
    elif mode == "role":
        want = spec.get("role")
        try:
            users = object_identity.list_users(base_dir=base_dir)
        except (OSError, ValueError, AttributeError):
            users = []
        out = [u.get("user_id") for u in users if want and want in (u.get("roles") or [])]
    return [str(u) for u in out if u]


def render_template(template: str, record: Mapping[str, Any]) -> str:
    """`{field}` substitution from the record -- no expressions, no logic.
    An unknown field renders empty (a missing due_date shouldn't blow up)."""
    class _Blank(dict):
        def __missing__(self, key):
            return ""
    try:
        return str(template or "").format_map(_Blank(record))
    except (ValueError, IndexError):
        return str(template or "")


def _view_for_recipient(
    user_id: str, rule: Mapping[str, Any], change: Mapping[str, Any],
    record: Mapping[str, Any], *, base_dir: Any,
) -> dict[str, Any] | None:
    """The row as `user_id` may read it, or None when this change must not
    reach them. Decided now, at delivery time, by the same read decision and
    field redaction the record API applies to that user, WHEN permissions are
    enforced (object_access.enforcement_enabled; otherwise the row is
    returned whole and nothing is withheld, as before):

    - the row itself is refused, or the policy / user cannot be read: nothing;
    - the rule's `match` names a field they cannot read: firing would tell
      them that field's value, so nothing;
    - an UPDATE none of whose changed fields they can read: nothing (it would
      only say "something you cannot see changed").

    The returned view is all a template may render from, so a field they
    cannot read renders empty and is never named."""
    try:
        enforcing = object_access.enforcement_enabled()
    except Exception:  # noqa: BLE001 - mode unknown: deliver nothing
        return None
    if not enforcing:
        # Same as the record API with enforcement off or audit-only: it serves
        # this user every row and field, so the whole row is theirs to see.
        return dict(record)
    access = object_access.access_for_user(user_id, base_dir=base_dir)
    if access is None:
        return None
    collection = str(change.get("collection") or "")
    view = access.readable(collection, record)
    if view is None:
        return None
    conditions = _json_field(rule.get("match"), {})
    if isinstance(conditions, dict) and any(field not in view for field in conditions):
        return None
    if _event_action(change) == "updated":
        changed = change.get("changed_fields")
        if not isinstance(changed, list) or not any(field in view for field in changed):
            return None
    return view


def _match_and_recipients(
    rule: Mapping[str, Any], change: Mapping[str, Any], *, base_dir: Any,
) -> list[tuple[str, dict[str, Any]]]:
    """Shared gating for every channel: apply the enabled flag, event-pattern,
    transition-aware match, recipient resolution, suppress_self, and de-dup.
    Returns [(user_id, view)], where view is the row cut down to what that
    user may read (see _view_for_recipient), or [] if this rule doesn't fire on
    this change. Keeps in_app and email delivery from drifting apart."""
    if not _truthy(rule.get("enabled"), default=True):
        return []
    if not event_pattern_matches(rule.get("event_pattern"), change.get("collection"), _event_action(change)):
        return []
    record = _record_for(change)
    if not _match_ok(rule, change, record):
        return []
    recipients = resolve_recipients(rule, record, base_dir=base_dir)
    if _truthy(rule.get("suppress_self"), default=True):
        actor = change.get("actor")
        recipients = [r for r in recipients if r != actor]
    # de-dup while preserving order (a role rule could name the same user twice)
    seen: set[str] = set()
    recipients = [r for r in recipients if not (r in seen or seen.add(r))]
    out = []
    for uid in recipients:
        view = _view_for_recipient(uid, rule, change, record, base_dir=base_dir)
        if view is not None:
            out.append((uid, view))
    return out


def _channel(rule: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    for channel in _json_field(rule.get("channels"), []):
        if isinstance(channel, dict) and channel.get("channel") == name:
            return channel
    return None


def notifications_for_change(
    rule: Mapping[str, Any], change: Mapping[str, Any], *, base_dir: Any,
) -> list[dict[str, str]]:
    """Every in_app notification record ONE rule implies for ONE change. Empty
    when the rule doesn't match, no recipient resolves, or the rule declares no
    in_app channel."""
    recipients = _match_and_recipients(rule, change, base_dir=base_dir)
    if not recipients:
        return []
    in_app = _channel(rule, "in_app")
    if not in_app:
        return []

    target = f"{change.get('collection')}/{change.get('record_id')}"
    return [
        {"user_id": uid, "kind": "notify", "target": target, "is_read": "false",
         "body": render_template(in_app.get("body_template") or "", view)}
        for uid, view in recipients
    ]


def email_intents_for_change(
    rule: Mapping[str, Any], change: Mapping[str, Any], *, base_dir: Any,
) -> list[dict[str, str]]:
    """The email messages ONE rule implies for ONE change: `{user_id, subject,
    body}` per recipient. Empty when the rule doesn't fire or declares no email
    channel. The engine stays side-effect-free of the actual send -- it names
    WHO and WHAT; the daemon maps user_id -> address and enqueues via
    object_email (01 outbox)."""
    recipients = _match_and_recipients(rule, change, base_dir=base_dir)
    if not recipients:
        return []
    email = _channel(rule, "email")
    if not email:
        return []

    target = f"{change.get('collection')}/{change.get('record_id')}"
    return [
        {"user_id": uid, "target": target,
         "subject": render_template(email.get("subject_template") or "", view),
         "body": render_template(email.get("body_template") or "", view)}
        for uid, view in recipients
    ]
