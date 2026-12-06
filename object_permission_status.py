"""Permission rollout status summaries for DBBASIC operators and Scroll."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

import object_identity
import object_permission_store
import object_permissions


def build_permissions_status(
    *,
    base_dir: Path | str,
    permissions: Mapping[str, Any],
    require_known_identity_users_env: str,
) -> dict[str, Any]:
    """Return a read-only summary of permission rollout readiness."""
    identity = identity_status(base_dir=base_dir)
    policy = policy_status(base_dir=base_dir, with_findings=True)
    readiness = readiness_status(policy, identity=identity, permissions=permissions)
    warnings = status_warnings(
        permissions=permissions,
        identity=identity,
        policy=policy,
        require_known_identity_users_env=require_known_identity_users_env,
    )

    return {
        "status": "ok" if policy["valid"] and identity["valid"] else "degraded",
        "permissions": dict(permissions),
        "identity": identity,
        "policy": policy,
        "coverage": coverage_status(),
        "readiness": readiness,
        "warnings": warnings,
        # What looks like a mistake in a schema file (a role in a field's
        # permissions that nobody holds, stored columns the schema does not
        # declare): object_schemas.schema_warnings, the schema's half of the
        # policy warnings in policy.findings. Report only.
        "schemas": {"warnings": object_permission_store.stored_schema_warnings(base_dir)},
    }


def identity_status(*, base_dir: Path | str) -> dict[str, Any]:
    """Return counts for the local identity store."""
    try:
        accounts = object_identity.list_accounts(base_dir=base_dir)
        users = object_identity.list_users(base_dir=base_dir)
        sessions = object_identity.list_sessions(base_dir=base_dir)
    except (OSError, ValueError) as exc:
        return {
            "valid": False,
            "error": str(exc),
            "accounts": {"count": 0, "active": 0, "disabled": 0},
            "users": {"count": 0, "active": 0, "disabled": 0},
            "sessions": {"count": 0, "active": 0, "revoked": 0},
        }

    return {
        "valid": True,
        "accounts": {
            "count": len(accounts),
            "active": _count_status(accounts, "active"),
            "disabled": _count_status(accounts, "disabled"),
        },
        "users": {
            "count": len(users),
            "active": _count_status(users, "active"),
            "disabled": _count_status(users, "disabled"),
        },
        "sessions": {
            "count": len(sessions),
            "active": sum(1 for session in sessions if session.get("active") is True),
            "revoked": sum(1 for session in sessions if session.get("revoked_at")),
        },
    }


def policy_status(*, base_dir: Path | str, with_findings: bool = False) -> dict[str, Any]:
    """Return a compact summary of the active permission policy.

    `findings` (the stored file's DRON mistakes) is computed only when asked
    for: it reads the file again, and the readiness checks that also call
    this do not need it."""
    try:
        policy_file_exists = object_permission_store.policy_path(base_dir).exists()
    except (OSError, ValueError) as exc:
        return _empty_policy_status(error=str(exc), policy_file_exists=False)

    try:
        policy = object_permission_store.load_policy(base_dir)
    except (OSError, ValueError) as exc:
        # A file that cannot be read (a directory, no permission) is as
        # unusable as one that does not parse: report it, never raise.
        what = "could not be read" if isinstance(exc, OSError) else "is invalid"
        return _empty_policy_status(
            error=f"Permission policy {what}: {exc}",
            policy_file_exists=policy_file_exists,
        )

    rules = policy.rules
    return {
        "valid": True,
        "policy_file_exists": policy_file_exists,
        "access_mode": policy.access_mode,
        # How the rules combine (object_permissions.combining_mode): "legacy"
        # unless the policy says otherwise.
        "combining": object_permissions.combining_mode(policy),
        "rules_count": len(rules),
        "allow_rules": sum(1 for rule in rules if rule.effect == "allow"),
        "deny_rules": sum(1 for rule in rules if rule.effect == "deny"),
        "require_rules": sum(1 for rule in rules if rule.effect == "require"),
        "roles_count": len(policy.roles),
        "user_roles_count": len(policy.user_roles),
        "admin_roles": list(policy.admin_roles),
        "principals": sorted({rule.principal for rule in rules}),
        "actions": sorted({action for rule in rules for action in rule.actions}),
        "collections": sorted({rule.collection for rule in rules if rule.collection is not None}),
        "objects": sorted({rule.object_id for rule in rules if rule.object_id is not None}),
        "temporary_rules": sum(
            1 for rule in rules if rule.valid_from is not None or rule.expires_at is not None
        ),
        # DRON mistakes in the stored file the engine reads loosely, each with
        # what the engine does with it today and how to fix it; `serious` ones
        # make the policy allow more than written. Report only: nothing here
        # changes a decision (object_permissions.stored_policy_findings). A
        # serious one on an allow rule also carries `applied`: False while
        # DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS stops the rule applying.
        # Then the warnings (kind "warning", never serious): a policy that
        # saves and works but probably not as meant (object_permissions.
        # policy_warnings). They never change a decision either.
        "findings": (object_permission_store.stored_policy_findings(base_dir)
                     + object_permission_store.stored_policy_warnings(base_dir)) if with_findings else [],
    }


def enforcement_readiness(
    *,
    base_dir: Path | str,
    permissions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the same readiness gate used by the HTTP server."""
    identity = identity_status(base_dir=base_dir)
    policy = policy_status(base_dir=base_dir)
    return readiness_status(policy, identity=identity, permissions=permissions)


NO_SIGN_IN_PATH_PROBLEM = (
    "No non-admin sign-in path: only the admin token and public grants reach this server."
)
PASSWORD_MODE_PROBLEM = (
    "Password access mode has no verifier; non-admin requests not matched by an allow "
    "rule are refused."
)


def enforced_problems(
    policy: Mapping[str, Any],
    *,
    identity: Mapping[str, Any],
    permissions: Mapping[str, Any],
) -> list[str]:
    """What an enforced box does about each readiness blocker, one sentence each.

    Readiness used to be a switch: any blocker turned a requested
    enforcement off, per request, and the box served everything. It is now
    diagnostics only. Enforcement stays on, and each of these says what the
    affected callers get instead, so the operator can tell a fenced box with
    a problem from an open one. Same order and conditions as readiness_status.
    """
    problems: list[str] = []
    if not permissions.get("admin_token_configured", False):
        problems.append(
            "No admin token (DBBASIC_ADMIN_TOKEN): nobody can use the permissions, identity "
            "or package APIs over HTTP; set it and restart."
        )
    if not identity["valid"]:
        problems.append(
            f"The identity store is unreadable ({identity.get('error')}): signed-in users get "
            "503 identity_store_unavailable until it is fixed on disk; requests without a "
            "credential get only what the policy grants anonymous callers."
        )
    if not policy["valid"]:
        problems.append(
            f"The permission policy cannot be used ({policy.get('error')}): non-admin requests "
            "get 503 permission_policy_unavailable until it is repaired (PUT /permissions/policy "
            "with the admin token)."
        )
        return problems
    access_mode = policy["access_mode"]
    if access_mode == "password":
        problems.append(PASSWORD_MODE_PROBLEM)
    if access_mode in {"registered", "subscription", "role_based", "private"} and (
        identity["valid"]
        and not _has_non_admin_identity_path(identity=identity, permissions=permissions)
    ):
        problems.append(NO_SIGN_IN_PATH_PROBLEM)
    return problems


def readiness_status(
    policy: Mapping[str, Any],
    *,
    identity: Mapping[str, Any] | None = None,
    permissions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return what would hurt if permission enforcement were on now.

    Advisory only. These were once blockers that switched a requested
    enforcement off (and the box open); enforcement no longer reads them.
    enforced_problems says what each one does to requests while enforced.
    """
    blockers: list[str] = []
    runtime = dict(permissions or {})

    if runtime and not runtime.get("admin_token_configured", False):
        blockers.append(
            "Admin recovery token must be configured before enforcement rollout."
        )

    if identity is not None and not identity["valid"]:
        blockers.append("Identity store must be readable before enforcement rollout.")

    if not policy["valid"]:
        blockers.append("Permission policy must be valid before enforcement rollout.")
    else:
        access_mode = policy["access_mode"]
        if access_mode == "password":
            blockers.append(
                "Password access mode needs a password verifier before enforcement rollout."
            )
        # A role-based policy with no allow grants is NOT a blocker: enforced, it denies
        # every non-admin request, which is the safe outcome, and it is the state of
        # every fresh box before its first policy or package (the admin token is the way
        # in). It blocked once, and a blocked enforcement used to run every request
        # unenforced -- the open box this gate exists to prevent. status_warnings says it.
        if (
            identity is not None
            and access_mode in {"registered", "subscription", "role_based", "private"}
            and not _has_non_admin_identity_path(identity=identity, permissions=runtime)
        ):
            blockers.append(
                "No non-admin identity path is available; enable trusted headers, "
                "guarded session login, password login, or create an active session "
                "before enforcement."
            )

    return {
        "can_enable_enforcement": not blockers,
        "blockers": blockers,
    }


def status_warnings(
    *,
    permissions: Mapping[str, Any],
    identity: Mapping[str, Any],
    policy: Mapping[str, Any],
    require_known_identity_users_env: str,
) -> list[str]:
    """Return non-blocking warnings for the active permission setup."""
    warnings: list[str] = []
    enforcement_requested = bool(
        permissions.get("enforcement_requested", permissions.get("enforcement_enabled", False))
    )
    enforcement_enabled = bool(permissions.get("enforcement_enabled", False))
    if not enforcement_requested and not enforcement_enabled:
        warnings.append("Permission enforcement is off.")
    if permissions.get("allow_unready_enforcement"):
        warnings.append(
            "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT no longer does anything: requested "
            "enforcement is always enforced. Remove it."
        )
    if not permissions["audit_enabled"]:
        warnings.append("Permission audit is off; enable audit mode before enforcement rollout.")
    if permissions.get("identity_source_refused"):
        warnings.append(
            f"Identity source refused, none is in use: {permissions['identity_source_refused']}. "
            "Sign-ins from it are treated as anonymous."
        )
    if permissions["trusted_headers_enabled"]:
        warnings.append(
            "Trusted identity headers are enabled; the reverse proxy must strip client-supplied identity headers."
        )
    elif (
        identity["valid"]
        and identity["sessions"]["active"] == 0
        and not permissions.get("identity_source_configured")
        and not _session_login_available(identity=identity, permissions=permissions)
        and not _password_login_available(identity=identity, permissions=permissions)
    ):
        warnings.append(
            "Trusted headers are off and no active DBBASIC sessions exist; non-admin requests will be anonymous."
        )
    if not permissions["require_known_identity_users"]:
        warnings.append(
            f"{require_known_identity_users_env} is off; admin code can mint sessions for unregistered users."
        )
    if identity["valid"] and identity["users"]["count"] == 0:
        warnings.append("No identity users are registered yet.")
    if policy["valid"] and denies_all_non_admin(policy):
        warnings.append(
            "Role-based policy has no allow grants; non-admin traffic is denied "
            "(save a policy with PUT /permissions/policy, or install packages)."
        )
    if policy["valid"]:
        findings = policy.get("findings") or []
        for finding in findings:
            if finding["serious"] and finding.get("applied") is False:
                # DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS is on.
                warnings.append(
                    "Permission policy has an allow rule that would allow more than written, "
                    f"{object_permissions.finding_text(finding)}."
                )
            elif finding["serious"]:
                warnings.append(
                    "Permission policy allows more than written, "
                    f"{object_permissions.finding_text(finding)}."
                )
        smaller = sum(1 for finding in findings if not finding["serious"] and finding.get("kind") != "warning")
        if smaller:
            warnings.append(
                f"Permission policy has {smaller} smaller mistake(s) the engine reads loosely; "
                "see policy.findings."
            )
    if policy["valid"] and policy["access_mode"] == "public":
        warnings.append("Public access mode allows read/execute without identity.")
    if policy["valid"] and policy["access_mode"] == "password":
        warnings.append(PASSWORD_MODE_PROBLEM)
    return warnings


def _has_non_admin_identity_path(
    *,
    identity: Mapping[str, Any],
    permissions: Mapping[str, Any],
) -> bool:
    if permissions.get("trusted_headers_enabled"):
        return True
    if permissions.get("identity_source_configured"):
        return True
    if _session_login_available(identity=identity, permissions=permissions):
        return True
    if _password_login_available(identity=identity, permissions=permissions):
        return True
    return bool(identity["sessions"]["active"])


def _session_login_available(
    *,
    identity: Mapping[str, Any],
    permissions: Mapping[str, Any],
) -> bool:
    return bool(
        permissions.get("session_login_enabled")
        and permissions.get("session_login_token_configured")
        and identity["users"]["active"] > 0
    )


def _password_login_available(
    *,
    identity: Mapping[str, Any],
    permissions: Mapping[str, Any],
) -> bool:
    """Password login is a sign-in path as soon as it is on, users or not.

    It used to require an active user, which made a one-click box (starter
    policy, password login, enforcement, no users until the owner opens
    /setup) "blocked" and, since 7994543, unable to start. The first user
    arrives through /setup, signup or the admin token; until then
    enforcement denies non-admins, which is what an empty box should do.
    """
    del identity
    return bool(permissions.get("password_login_enabled"))


def denies_all_non_admin(policy: Mapping[str, Any]) -> bool:
    return policy.get("access_mode") == "role_based" and policy.get("allow_rules") == 0


def coverage_status() -> dict[str, list[str]]:
    """Return route groups covered by permission policy checks."""
    return {
        "policy_checked": [
            "object execution and mutation routes",
            "object source, state, logs, files, metadata, and versions",
            "collection record read, create, update, and delete routes",
        ],
        "admin_gated": [
            "permissions policy, status, check, and audit routes",
            "identity account, user, and session routes",
            "schema metadata routes",
            "package install and restore routes",
            "event publish, retention, and subscription routes",
        ],
    }


def _empty_policy_status(*, error: str, policy_file_exists: bool) -> dict[str, Any]:
    return {
        "valid": False,
        "error": error,
        "policy_file_exists": policy_file_exists,
        "access_mode": None,
        "combining": None,
        "rules_count": 0,
        "allow_rules": 0,
        "deny_rules": 0,
        "roles_count": 0,
        "user_roles_count": 0,
        "admin_roles": [],
        "principals": [],
        "actions": [],
        "collections": [],
        "objects": [],
        "temporary_rules": 0,
        "findings": [],
    }


def _count_status(items: list[dict[str, Any]], status: str) -> int:
    return sum(1 for item in items if item.get("status") == status)
