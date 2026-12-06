"""Compatibility constants for the DBBASIC Object HTTP API.

This is not a router. It records the response fields and paths existing clients
expect so future server code can be tested against the same contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

OBJECTS_PATH = "/objects"
OBJECT_PATH = "/objects/{object_id}"
OBJECT_STATION_PATH = "/objects/{object_id}@{station_id}"
ADMIN_OBJECTS_PATH = "/admin/objects"
ADMIN_OBJECT_PATH = "/admin/objects/{object_id}"
ADMIN_COLLECTIONS_PATH = "/admin/collections"
ADMIN_COLLECTION_PATH = "/admin/collections/{collection}"
ADMIN_COLLECTION_RECORDS_PATH = "/admin/collections/{collection}/records"
ADMIN_COLLECTION_RECORD_PATH = "/admin/collections/{collection}/records/{record_id}"
ADMIN_COLLECTION_CHANGES_PATH = "/admin/collections/{collection}/changes"
ADMIN_COLLECTION_RECORD_CHANGES_PATH = (
    "/admin/collections/{collection}/records/{record_id}/changes"
)
ADMIN_SCHEMAS_PATH = "/admin/schemas"
ADMIN_SCHEMA_PATH = "/admin/schemas/{collection}"
ADMIN_IDENTITY_ACCOUNTS_PATH = "/admin/identity/accounts"
ADMIN_IDENTITY_ACCOUNT_PATH = "/admin/identity/accounts/{account_id}"
ADMIN_IDENTITY_USERS_PATH = "/admin/identity/users"
ADMIN_IDENTITY_USER_PATH = "/admin/identity/users/{user_id}"
ADMIN_IDENTITY_USER_PASSWORD_PATH = "/admin/identity/users/{user_id}/password"
ADMIN_IDENTITY_SOURCES_FORGET_PATH = "/admin/identity/sources/forget"
ADMIN_IDENTITY_SESSIONS_PATH = "/admin/identity/sessions"
ADMIN_IDENTITY_SESSION_PATH = "/admin/identity/sessions/{session_id}"
# Per-name device tokens (ddt_, object_device_tokens): issue, list, revoke.
ADMIN_DEVICE_TOKENS_PATH = "/admin/device-tokens"
ADMIN_DEVICE_TOKEN_PATH = "/admin/device-tokens/{name}"
# Replication (off unless DBBASIC_ENABLE_REPLICATION): what a follower reads
# from the primary with a read-only replication key (drk_), and the admin
# routes that issue, list and revoke those keys.
REPLICATION_PREFIX = "/replication/"
REPLICATION_CHANGES_PATH = "/replication/changes"
REPLICATION_SNAPSHOT_PATH = "/replication/snapshot"
REPLICATION_DIGEST_PATH = "/replication/digest"
REPLICATION_STATUS_PATH = "/replication/status"
ADMIN_REPLICATION_PATH = "/admin/replication"
ADMIN_REPLICATION_KEYS_PATH = "/admin/replication/keys"
ADMIN_REPLICATION_KEY_PATH = "/admin/replication/keys/{key_id}"
# Promotion and fencing (replication plan, phase 6): a person's acts, admin only.
ADMIN_REPLICATION_PROMOTE_PATH = "/admin/replication/promote"
ADMIN_REPLICATION_FENCE_PATH = "/admin/replication/fence"
ADMIN_REPLICATION_REJOIN_PATH = "/admin/replication/rejoin"
COLLECTIONS_PATH = "/collections"
COLLECTION_PATH = "/collections/{collection}"
COLLECTION_RECORDS_PATH = "/collections/{collection}/records"
COLLECTION_RECORD_PATH = "/collections/{collection}/records/{record_id}"
COLLECTION_CHANGES_PATH = "/collections/{collection}/changes"
COLLECTION_RECORD_CHANGES_PATH = "/collections/{collection}/records/{record_id}/changes"
SCHEMAS_PATH = "/schemas"
SCHEMA_PATH = "/schemas/{collection}"
EVENTS_PATH = "/events"
EVENT_DELIVERIES_PATH = "/events/deliveries"
EVENT_SUBSCRIPTIONS_PATH = "/events/subscriptions"
PACKAGES_PATH = "/packages"
PACKAGE_PATH = "/packages/{package_id}"
PACKAGE_INSTALL_PATH = "/packages/{package_id}/install"
PACKAGE_RESTORE_PATH = "/packages/{package_id}/restore"
PACKAGE_CHANGES_PATH = "/packages/{package_id}/changes"
ADMIN_STATUS_PATH = "/admin/status"
ADMIN_STORAGE_PATH = "/admin/storage"
ADMIN_COLLECTION_COMPACT_PATH = "/admin/collections/{collection}/compact"
ADMIN_CHANGES_PATH = "/admin/changes"
ADMIN_OPS_PATH = "/admin/ops"
ADMIN_BACKUPS_PATH = "/admin/backups"
# Scheduled backups to a destination off the box (object_backup_schedule):
# status, "back up now" and "restore-test the newest snapshot now".
ADMIN_SCHEDULED_BACKUPS_PATH = "/admin/backups/scheduled"
ADMIN_SCHEDULED_BACKUPS_RUN_PATH = "/admin/backups/scheduled/run"
ADMIN_SCHEDULED_BACKUPS_TEST_PATH = "/admin/backups/scheduled/test"
ADMIN_FILES_PATH = "/admin/files"
ADMIN_OBJECT_FILES_PATH = "/admin/files/{object_id}"
ADMIN_RECONCILES_PATH = "/admin/reconciles"
ADMIN_RECONCILE_PATH = "/admin/reconciles/{id}"
ADMIN_RECONCILE_RESOLVE_PATH = "/admin/reconciles/{id}/resolve"
WEBHOOKS_PATH = "/webhooks"
# The box's public exchange profile (docs/box-to-box-exchange.md), served by
# the app-exchange package's site_exchange_profile object when installed.
EXCHANGE_PROFILE_PATH = "/.well-known/dbbasic"
EXCHANGE_PROFILE_OBJECT_ID = "site_exchange_profile"
DAEMON_STATUS_PATH = "/daemon/status"
DAEMON_SCHEDULER_TASKS_PATH = "/daemon/scheduler/tasks"
DAEMON_SCHEDULER_TASK_PATH = "/daemon/scheduler/tasks/{task_id}"
DAEMON_QUEUE_MESSAGES_PATH = "/daemon/queue/messages"
DAEMON_QUEUE_MESSAGE_PATH = "/daemon/queue/messages/{message_id}"
IDENTITY_PATH = "/identity"
IDENTITY_ACCOUNTS_PATH = "/identity/accounts"
IDENTITY_ACCOUNT_PATH = "/identity/accounts/{account_id}"
IDENTITY_ACCOUNT_STATUS_PATH = "/identity/accounts/{account_id}/status"
IDENTITY_ACCOUNT_SUBSCRIPTIONS_PATH = "/identity/accounts/{account_id}/subscriptions"
IDENTITY_USERS_PATH = "/identity/users"
IDENTITY_USER_PATH = "/identity/users/{user_id}"
IDENTITY_USER_PASSWORD_PATH = "/identity/users/{user_id}/password"
IDENTITY_USER_STATUS_PATH = "/identity/users/{user_id}/status"
IDENTITY_USER_ROLES_PATH = "/identity/users/{user_id}/roles"
IDENTITY_USER_OFFBOARD_PATH = "/identity/users/{user_id}/offboard"
IDENTITY_SESSIONS_PATH = "/identity/sessions"
IDENTITY_SESSION_PATH = "/identity/sessions/{session_id}"
IDENTITY_CURRENT_SESSION_PATH = "/identity/session"
LOGIN_PATH = "/login"
LOGOUT_PATH = "/logout"
SIGNUP_PATH = "/signup"
VERIFY_EMAIL_PATH = "/verify"
PASSWORD_RESET_PATH = "/reset"
PASSWORD_RESET_CONFIRM_PATH = "/reset/confirm"
MCP_PATH = "/api/mcp"
SEARCH_PATH = "/api/search"
AI_CHAT_PATH = "/api/ai/chat"
TTS_PATH = "/api/tts"
STT_PATH = "/api/stt"
READ_PATH = "/api/read"
USER_FILES_PATH = "/api/files"
WEBDAV_PATH = "/dav"
SCHEMA_META_PATH = "/api/schema"
FLAGS_PATH = "/api/flags"
ACTIVITY_PATH = "/api/activity"
PREFS_PATH = "/prefs"
PREF_PATH = "/prefs/{key}"
PERMISSIONS_POLICY_PATH = "/permissions/policy"
PERMISSIONS_STATUS_PATH = "/permissions/status"
PERMISSIONS_CHECK_PATH = "/permissions/check"
PERMISSIONS_AUDIT_PATH = "/permissions/audit"
PERMISSIONS_UNSHIPPED_PATH = "/permissions/unshipped"
PERMISSIONS_WHY_PATH = "/permissions/why"

SOURCE_QUERY = {"source": "true", "format": "json"}
STATE_QUERY = {"state": "true"}
METADATA_QUERY = {"metadata": "true"}
FILES_QUERY = {"files": "true"}
FILE_QUERY = {"file": "name"}
LOGS_QUERY = {"logs": "true", "format": "json", "limit": "100"}
LOGS_TAIL_QUERY = {"logs": "true", "tail": "100"}
SOURCE_CHANGES_QUERY = {"source_changes": "true", "limit": "100"}
CHANGES_QUERY = {"changes": "true", "limit": "100"}
VERSIONS_QUERY = {"versions": "true", "limit": "10"}

RESPONSE_FIELDS: dict[str, frozenset[str]] = {
    "object_list": frozenset({"status", "objects", "count"}),
    "collection_list": frozenset({"status", "collections", "count"}),
    "collection": frozenset({"status", "collection"}),
    "record_list": frozenset({"status", "collection", "records", "count", "total"}),
    "record": frozenset({"status", "collection", "record"}),
    "record_changes": frozenset({"status", "collection", "changes", "count", "total"}),
    "schema_list": frozenset({"status", "schemas", "count"}),
    "schema": frozenset({"status", "schema"}),
    "event_list": frozenset({"status", "events", "count", "total"}),
    "event": frozenset({"status", "event"}),
    "event_retention": frozenset({"status", "retention"}),
    "event_delivery_list": frozenset({"status", "deliveries", "count", "total"}),
    "event_subscription_list": frozenset(
        {"status", "subscriptions", "count", "total"}
    ),
    "event_subscription": frozenset({"status", "subscription"}),
    "package_list": frozenset({"status", "packages", "count"}),
    "package": frozenset({"status", "package"}),
    "package_dry_run": frozenset({"status", "dry_run", "change"}),
    "package_install": frozenset({"status", "install", "changes", "restore_point"}),
    "package_restore": frozenset(
        {"status", "restore", "changes", "restore_point", "from_change"}
    ),
    "package_restore_preview": frozenset(
        {"status", "preview", "policy_diff", "policy_diff_hash", "restore_point", "from_change"}
    ),
    "package_changes": frozenset({"status", "package_id", "changes", "count", "total"}),
    "admin_changes": frozenset({"status", "changes", "count", "total"}),
    "admin_status": frozenset(
        {"status", "timestamp", "version", "health", "inventory", "capabilities", "packages"}
    ),
    "admin_storage": frozenset({"status", "append_collections"}),
    "collection_compact": frozenset(
        {"status", "collection", "rows_before", "rows_after", "bytes_before", "bytes_after", "duration_ms"}
    ),
    "daemon_status": frozenset(
        {"status", "timestamp", "daemon", "scheduler", "queue", "events", "cleanup"}
    ),
    "daemon_scheduler_task_list": frozenset({"status", "tasks", "count", "total"}),
    "daemon_scheduler_task": frozenset({"status", "task"}),
    "daemon_queue_message_list": frozenset({"status", "messages", "count", "total"}),
    "daemon_queue_message": frozenset({"status", "message"}),
    "identity": frozenset({"status", "subject", "auth", "permissions"}),
    "identity_account_list": frozenset({"status", "accounts", "count"}),
    "identity_account": frozenset({"status", "account"}),
    "identity_user_list": frozenset({"status", "users", "count"}),
    "identity_user": frozenset({"status", "user"}),
    "identity_session_list": frozenset({"status", "sessions", "count"}),
    "identity_session_create": frozenset({"status", "session", "token"}),
    "identity_session": frozenset({"status", "session"}),
    "identity_current_session": frozenset({"status", "session"}),
    "create_object": frozenset({"status", "object_id", "message"}),
    "error": frozenset({"status", "error"}),
    "replication_changes": frozenset(
        {"status", "epoch", "entries", "last_seq", "chain", "head_seq", "oldest_seq", "has_more"}
    ),
    "replication_cursor_gone": frozenset({"status", "error", "oldest_seq", "head_seq", "epoch"}),
    "replication_cursor_conflict": frozenset({"status", "error", "epoch", "head_seq"}),
    "replication_not_primary": frozenset({"status", "error", "role", "primary", "epoch"}),
    "replication_snapshot": frozenset(
        {"status", "collection", "epoch", "seq", "chain", "fields", "schema_sha256", "count",
         "records"}
    ),
    "replication_digest": frozenset({"status", "role", "epoch", "collections"}),
    "replication_digest_collection": frozenset({"seq", "count", "hash", "schema_sha256"}),
    "replication_status_primary": frozenset(
        {"status", "role", "epoch", "epoch_started_after_seq", "epoch_chain", "epoch_floors", "head_seq",
         "oldest_seq", "collections"}
    ),
    # The admin token also gets journal_bytes; a key that can read nothing
    # here gets replication_status_bare whatever the box's role.
    "replication_status_primary_admin": frozenset(
        {"status", "role", "epoch", "epoch_started_after_seq", "epoch_chain", "epoch_floors", "head_seq",
         "oldest_seq", "journal_bytes", "collections"}
    ),
    "replication_status_bare": frozenset({"status", "role", "epoch"}),
    "replication_status_other": frozenset({"status", "role", "epoch", "primary"}),
    # A fenced box also names who fenced it and what it set aside.
    "replication_status_fenced": frozenset(
        {"status", "role", "epoch", "primary", "fenced_by", "set_aside"}),
    # POST /admin/replication/promote, /fence and /rejoin (phase 6).
    "replication_promoted": frozenset(
        {"status", "role", "epoch", "started_after_seq", "chain", "old_primary", "next_steps",
         "reaction_cursors", "resumed", "floors", "undone_entries", "row_reactions",
         "reaction_cursor_ahead_seconds"}),
    "replication_fenced": frozenset({"status", "role", "fenced_by", "set_aside", "changed"}),
    "replication_rejoined": frozenset({"status", "role", "primary", "from_role", "next_steps"}),
    "replication_act_refused": frozenset({"status", "error", "code"}),
    "replication_key_issued": frozenset(
        {"status", "key_id", "name", "collections", "created_at", "last_used_at", "revoked_at",
         "key"}
    ),
    "admin_replication": frozenset({"status", "replication"}),
    "replication_key_list": frozenset({"status", "keys", "count"}),
    "replication_key": frozenset(
        {"key_id", "name", "collections", "created_at", "last_used_at", "revoked_at"}
    ),
    "replication_key_revoked": frozenset({"status", "key"}),
    "source": frozenset({"status", "object_id", "source"}),
    "update_source": frozenset({"status", "message", "version_id", "object_id"}),
    "state": frozenset({"status", "object_id", "state"}),
    "metadata": frozenset({"status", "object_id", "metadata"}),
    "files": frozenset({"status", "object_id", "files", "count"}),
    "file_list": frozenset({"status", "files", "count", "total"}),
    "logs": frozenset({"status", "object_id", "logs", "count"}),
    "logs_tail": frozenset(
        {"status", "object_id", "logs", "count", "order", "tail", "offset", "has_more",
         "next_offset", "newest_entry_id", "newest_timestamp"}
    ),
    "source_changes": frozenset({"status", "object_id", "changes", "count", "total"}),
    "object_changes": frozenset({"status", "object_id", "changes", "count", "total"}),
    "versions": frozenset({"status", "object_id", "versions", "count"}),
    "version": frozenset({"status", "object_id", "version"}),
    "rollback": frozenset({"status", "message", "version_id", "object_id"}),
    "destroy_object": frozenset({"status", "message", "object_id"}),
    "permissions_policy": frozenset({"status", "policy"}),
    "permissions_status": frozenset(
        {"status", "permissions", "identity", "policy", "coverage", "readiness", "warnings"}
    ),
    "permissions_check": frozenset({"status", "decision"}),
    "permissions_audit": frozenset({"status", "entries", "count"}),
    "permissions_unshipped": frozenset(
        {"status", "rules", "count", "policy_rules", "installed_packages", "warnings"}
    ),
    "prefs": frozenset({"status", "prefs"}),
    "pref": frozenset({"status", "key", "value"}),
    "flags": frozenset({"status", "flags"}),
}


def required_response_fields(response_name: str) -> frozenset[str]:
    """Return required top-level fields for a named compatibility response."""
    try:
        return RESPONSE_FIELDS[response_name]
    except KeyError as exc:
        raise ValueError(f"Unknown HTTP API response shape: {response_name}") from exc


def missing_response_fields(response_name: str, payload: Mapping[str, Any]) -> set[str]:
    """Return required compatibility fields missing from a response payload."""
    return set(required_response_fields(response_name) - payload.keys())
