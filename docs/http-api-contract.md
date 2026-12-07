# HTTP API Contract

This document records the HTTP shape DBBASIC Object Server should preserve while
the public server is rebuilt.

The goal is compatibility. Existing clients, MCP tools, Scroll, scripts, and
automation should not need a new API shape just because the internals become
cleaner.

Examples use:

```text
http://127.0.0.1:8001
```

Do not replace these examples with private LAN IPs, cloud IPs, customer domains,
or deployment-specific station names.

## Client Defaults

Existing clients expect JSON by default and commonly send:

```http
Accept: application/json
Authorization: Token <token>
```

Authentication is required for source, state, logs, versions, object creation,
source updates, rollback, and destructive deletes. Basic object execution may be
public or authenticated depending on server policy and the object being called.

The current public ASGI slice enforces that sensitive read surface with the
temporary admin token from `DBBASIC_ADMIN_TOKEN` by default. A deployment can
opt in to `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true` so active DBBASIC sessions
with an admin role can pass the same gate. Source update and rollback also
require `DBBASIC_ENABLE_SOURCE_WRITES=true`. The real role, object, and row
permission system still needs to replace this temporary admin boundary before
general use.

A request with more than one `Authorization` header is refused with `400`
(`Multiple Authorization headers are not allowed`) on every route, before any
credential is read: a proxy and this server must not be able to disagree about
which one counts. A request whose token an external
[identity source](permissions-model.md#identity-sources) could not check
(verify service busy or unreachable) is answered `503` with `Retry-After`,
never treated as anonymous.

## Correlation IDs

Every HTTP response includes:

```http
X-DBBASIC-Correlation-ID: <uuid-v4>
```

Clients may send their own UUIDv4 correlation ID:

```http
X-DBBASIC-Correlation-ID: 123e4567-e89b-42d3-a456-426614174000
```

Missing, empty, or invalid values are replaced with a server-generated UUIDv4.
The response header always contains the accepted value. Source update responses,
rollback responses, and execution error bodies also include `correlation_id`.

The same ID is written into source version metadata, source-change entries,
object-owned runtime logs, execution error logs, and permission audit entries
when those records are created inside the request. Scroll and AI tools can use
that ID to connect one user action to the source version, logs, permission
decision, and runtime error it produced.

## Resource IDs

New DBBASIC-facing URL and API resources should use UUIDv4 IDs by default:

- record IDs
- account and user IDs
- session/action/change IDs
- package install and restore IDs
- external links and imported resource handles

Imported systems may keep legacy compatibility IDs. For example, a Django table
with integer primary keys can be imported with its old ID preserved in a
compatibility column, while the DBBASIC route-facing `id` should be UUIDv4 for
new records. This keeps URLs non-enumerable, makes exports easier to merge, and
avoids coupling object packages to one database sequence.

The current identity registry generates UUIDv4 account IDs, user IDs, and
session IDs when the server creates them. It still accepts existing string
account/user IDs and legacy `sess_...` session rows so old clients, Scroll
prototypes, and migration tools do not break while the public runtime is being
extracted.

## Health

Plain health is a public liveness check:

```http
GET /health
```

Response:

```json
{
  "status": "ok"
}
```

Detailed health is for operators, Scroll, and future cluster routing:

```http
GET /health?capacity=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "version": "0.0.1",
  "station_id": "standalone",
  "uptime": "2h 10m",
  "requests": 120,
  "errors": 0,
  "rps": 1.4,
  "objects": {
    "count": 4
  },
  "capacity": {
    "requests": {
      "in_flight": 1,
      "max": 64,
      "available": 63,
      "limited": true
    },
    "object_executions": {
      "in_flight": 0,
      "max": 8,
      "available": 8,
      "limited": true
    }
  },
  "checks": {
    "storage": {
      "status": "ok"
    }
  }
}
```

`GET /health?metrics=true` returns the same detailed health payload plus a
`metrics` object with request counts, status counts, response timing, top paths,
and recent HTTP errors. This preserves the older dashboard/Scroll direction
without exposing those details through the public liveness route.

## Admin Status

Admin status is the compact operator snapshot Scroll and staging dashboards can
use instead of stitching together many routes on first load:

```http
GET /admin/status
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "timestamp": "2026-01-01T00:00:00+00:00",
  "version": "0.0.1",
  "station_id": "standalone",
  "health": {
    "status": "ok",
    "metrics": {}
  },
  "alerts": [],
  "inventory": {
    "objects": 4,
    "collections": 2,
    "schemas": 2,
    "packages": 3
  },
  "capabilities": {
    "source_writes": {
      "enabled": false,
      "env": "DBBASIC_ENABLE_SOURCE_WRITES"
    },
    "file_writes": {
      "enabled": false,
      "env": "DBBASIC_ENABLE_FILE_WRITES",
      "max_bytes": 1048576,
      "max_bytes_env": "DBBASIC_MAX_OBJECT_FILE_BYTES"
    },
    "package_installs": {
      "enabled": false,
      "env": "DBBASIC_ENABLE_PACKAGE_INSTALLS"
    },
    "permission_enforcement": {
      "enabled": true,
      "requested": true,
      "blocked": false,
      "mode": "enforced",
      "env": "DBBASIC_ENABLE_PERMISSION_ENFORCEMENT",
      "problems": ["No non-admin sign-in path: only the admin token and public grants reach this server."],
      "blockers": ["No non-admin sign-in path: only the admin token and public grants reach this server."],
      "fix": "GET /permissions/status (admin token) shows each problem. ..."
    },
    "identity": {
      "trusted_headers_enabled": false,
      "require_known_identity_users": true,
      "session_login_enabled": false,
      "session_login_token_configured": false,
      "session_admin_gates_enabled": false,
      "session_admin_gates_env": "DBBASIC_ENABLE_SESSION_ADMIN_GATES"
    }
  },
  "packages": [
    {
      "id": "system-dashboard",
      "name": "System Dashboard",
      "version": "0.1.0",
      "status": "installed",
      "install": {
        "installed_count": 1,
        "installable_count": 1,
        "safe_to_install": true,
        "install_enabled": false,
        "warnings": []
      },
      "changes": {
        "total": 1,
        "latest": {
          "action": "installed"
        }
      }
    }
  ],
  "permissions": {
    "enforcement_enabled": true,
    "audit_enabled": true,
    "mode": "enforced",
    "readiness": {
      "ready": false
    },
    "warnings": []
  }
}
```

`alerts` is a list of sentences an operator must read first; it is empty when
all is well. It carries permission problems while enforcement is on
("Permission enforcement is ON, and ..."; enforcement stays on, the sentence
says what the problem does to which callers), a missing or failing
scheduled backup, and a sign-in lockout that cannot read the ops log it counts
failed attempts in ("Sign-in lockout is not working: ..."). Under `capabilities.permission_enforcement`, `mode` is
`off`, `audit` or `enforced`, `problems` names each problem and `fix` says
what to do. `blockers` is a deprecated alias of `problems`, and `blocked` is
always `false` (a requested enforcement can no longer be blocked); both are
kept for one release.

If the server is degraded, the route may return `503` with the same response
shape and `"status": "degraded"`. This route is admin-token gated because it
contains configuration, package, and capacity details.

## Daemon Status

Daemon status is the read-only operator snapshot for the scheduler, queue,
event delivery, and cleanup primitives:

```http
GET /daemon/status
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "timestamp": "2026-01-01T00:00:00+00:00",
  "daemon": {
    "mode": "polling",
    "croniter_available": true,
    "object_roots": {
      "count": 1
    },
    "triggers": {
      "scheduler": {
        "object_id": "scheduler",
        "source_present": true
      },
      "queue": {
        "object_id": "queue",
        "source_present": true
      },
      "events": {
        "object_id": "events",
        "source_present": true
      }
    }
  },
  "scheduler": {
    "object_id": "scheduler",
    "source_present": true,
    "tasks": {
      "total": 2,
      "active": 1,
      "due": 1,
      "future": 0,
      "invalid": 0,
      "next_run": 1767225600,
      "next_run_iso": "2026-01-01T00:00:00+00:00"
    }
  },
  "queue": {
    "object_id": "queue",
    "source_present": true,
    "messages": {
      "total": 3,
      "pending_visible": 1,
      "pending_delayed": 1,
      "expired_pending": 0,
      "invalid": 0
    }
  },
  "events": {
    "object_id": "events",
    "source_present": true,
    "events": {
      "total": 10,
      "latest": {
        "id": "evt_123",
        "event_type": "collection.record.created",
        "timestamp": 1767225600
      }
    },
    "subscriptions": {
      "total": 2,
      "by_delivery_status": {
        "ok": 1,
        "failed": 1
      },
      "pending_deliveries": 1
    }
  },
  "cleanup": {
    "event_retention": {
      "keep_count": 1000,
      "keep_seconds": 604800
    },
    "rate_limit_files": 0
  }
}
```

This endpoint does not execute daemon work or expose event payloads. It reads
the same TSV state that the daemon uses so Scroll can show due scheduler tasks,
visible/delayed queue messages, failed subscription delivery, event retention,
and cleanup pressure without requiring a separate queue dashboard service.

## Daemon Scheduler And Queue Controls

Scheduler and queue controls are admin-token gated. They operate on the same
`data/state/scheduler/state.tsv` and `data/state/queue/state.tsv` files that
`object_daemon.py` already polls, so the HTTP API can manage work without
introducing Celery, Redis, Flower, or a second queue service.

These routes redact task/message payloads by default. Pass
`include_payload=true` only on trusted operator screens.

```http
GET /daemon/scheduler/tasks?status=active&limit=100&offset=0
POST /daemon/scheduler/tasks
PATCH /daemon/scheduler/tasks/{task_id}
DELETE /daemon/scheduler/tasks/{task_id}

GET /daemon/queue/messages?status=pending&queue_name=default&limit=100&offset=0
POST /daemon/queue/messages
PATCH /daemon/queue/messages/{message_id}
DELETE /daemon/queue/messages/{message_id}
Authorization: Token <token>
```

Create one scheduled task:

```json
{
  "object_id": "system_dashboard",
  "method": "POST",
  "type": "onetime",
  "schedule": "2026-07-01T12:00:00Z",
  "payload": {
    "refresh": true
  }
}
```

Response:

```json
{
  "status": "ok",
  "task": {
    "id": "018ff3f4-5f80-4df0-8e25-bcf6ad6fda01",
    "object_id": "system_dashboard",
    "method": "POST",
    "type": "onetime",
    "schedule": "2026-07-01T12:00:00Z",
    "status": "active",
    "next_run": 1782907200,
    "payload_present": true
  }
}
```

`type` is `cron`, `onetime` or `interval` (`schedule` in whole seconds).
Rows an object created for itself with `_schedule` also appear here, with
`"kind": "object_method"` and a function name in `method`
(docs/runtime-contract.md "Self-Scheduled Methods").

Patch examples:

```json
{"status": "paused"}
```

```json
{"next_run": "2026-07-01T13:00:00Z"}
```

Enqueue one message:

```json
{
  "object_id": "system_dashboard",
  "method": "POST",
  "queue_name": "default",
  "priority_level": 5,
  "payload": {
    "refresh": true
  }
}
```

Response:

```json
{
  "status": "ok",
  "message": {
    "id": "2de66c27-149b-475b-a6f0-0c08a8d850f5",
    "queue_name": "default",
    "message": {
      "object_id": "system_dashboard",
      "method": "POST",
      "payload_present": true
    },
    "priority_level": 5,
    "status": "pending"
  }
}
```

Queue patch actions:

```json
{"action": "cancel"}
```

```json
{"action": "retry"}
```

These controls are for trusted operators. They do not change the rule that
untrusted object execution still needs a stronger worker boundary, quotas, and
permission enforcement before public signup is safe.

## Rate Limits

When `DBBASIC_RATE_LIMIT_REQUESTS` is set above zero, the server rate-limits
non-health traffic before reading request bodies or running object code. Plain
`GET /health` is excluded so load balancers and uptime checks keep working under
pressure.

The current public server uses a valid admin token as the rate-limit identity
for admin requests. Other requests use the client IP address. Proxy headers such
as `X-Forwarded-For` are ignored unless `DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS`
is enabled on a server that is only reachable through a trusted reverse proxy.
The client address is then the `X-Forwarded-For` entry
`DBBASIC_TRUSTED_PROXY_HOPS` (default 1) from the right; entries the client
wrote further left are ignored.

Limit response:

```http
429 Too Many Requests
Retry-After: 30
```

```json
{
  "status": "error",
  "error": "Rate limit exceeded",
  "retry_after": 30,
  "limit": 1000,
  "window_seconds": 60
}
```

## Identity

Scroll and gateway code can inspect the subject the object server will use for
permission checks:

```http
GET /identity
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "subject": {
    "user_id": "7",
    "account_id": "acme",
    "roles": ["sales"],
    "subscriptions": ["pro"],
    "authenticated": true
  },
  "auth": {
    "method": "trusted_headers",
    "trusted_headers_enabled": true,
    "trusted_headers_present": true
  },
  "permissions": {
    "enforcement_enabled": true,
    "enforcement_requested": true,
    "enforcement_blocked": false,
    "audit_enabled": true,
    "mode": "enforced"
  }
}
```

`mode` is `off`, `audit` or `enforced`. `enforcement_blocked` is deprecated
and always `false`; it is kept for one release.

Current auth methods are:

- `anonymous` - no trusted identity was accepted.
- `admin_token` - `Authorization: Token <DBBASIC_ADMIN_TOKEN>` or Bearer matched
  the server admin token.
- `session_token` - `Authorization: Token <session-token>` or Bearer matched an
  active file-backed DBBASIC identity session.
- `trusted_headers` - `DBBASIC_PERMISSION_TRUST_HEADERS=true` and at least one
  `X-DBBASIC-*` identity header was present.

Trusted identity headers are ignored unless explicitly enabled. This keeps the
current staging server safe while giving future login/session gateways and
Scroll one stable endpoint for the active account, user, roles, and
subscriptions.

### Identity Accounts And Users

The server has a small file-backed identity registry so sessions can be minted
from known users instead of every client inventing its own subject payload. These
routes are admin-gated.

Accounts are stored under `data/identity/accounts.tsv`:

```http
GET /identity/accounts
Authorization: Token <admin-token>
```

```http
POST /identity/accounts
Authorization: Token <admin-token>
Content-Type: application/json
```

```json
{
  "account_id": "acme",
  "name": "Acme Corp",
  "subscriptions": ["pro"]
}
```

Users are stored under `data/identity/users.tsv`:

```http
GET /identity/users
Authorization: Token <admin-token>
```

```http
GET /identity/users?account_id=acme
Authorization: Token <admin-token>
```

```http
POST /identity/users
Authorization: Token <admin-token>
Content-Type: application/json
```

```json
{
  "user_id": "u_7",
  "account_id": "acme",
  "email": "alice@example.com",
  "display_name": "Alice",
  "roles": ["sales"],
  "subscriptions": ["team"]
}
```

Credentials still stored under the new `user_id` with no user behind them
(left by a user removed from `users.tsv` by hand, or by a create that stopped
half way) would be inherited by the new user: a password in
`credentials.tsv`, sessions still signed in (not ended, not expired) in
`sessions.tsv`, API keys in `api_keys.tsv`. Whoever holds such a session
token or key would be signed in as the new user the moment its row appears.
So the create is refused with `400` and the error says what was found;
nothing is changed. Pick another id, or clear them with
`python -m object_identity_cli clear-leftovers --user-id <id>` (removes the
password, ends the sessions, deletes the keys; refused for an id that has a
user). For a password alone, `remove-password --user-id <id>` also works for
such an id although it has no user. The CLI's `create-user` refuses the same
way. If one of those files cannot be read, the create answers `503`
`identity_store_unavailable`. A signup, whose id is new and random, clears
them instead and logs a warning (`dbbasic.object_identity`); if clearing
fails, no user is created. First-time setup and `create-superuser` write the
chosen password before creating the user, replacing any such row, and take it
back if creating the user then fails, so no admin is left without the
password that was chosen for it; they end sessions and delete API keys left
under the id, with the same warning.

An optional `identity_source` (a source name such as `http_verify`; default
none) links the user to an [identity source](permissions-model.md#identity-sources):
only a linked user may be signed in by that source's answer for the same user
id. Every user payload carries `identity_source` (`null` when unlinked). The
shell sets or clears it on an existing user with
`python -m object_identity_cli set-identity-source --user-id 7 --source http_verify`
(or `--unlink`).

Single-record reads are:

```http
GET /identity/accounts/acme
GET /identity/users/u_7
```

`status` can be `active`, `disabled` or `pending` (a self-registered user who
has not confirmed their email). Disabled accounts and users cannot mint new
sessions. A disabled account also refuses every session and API key its users
already hold; see "Account Status" below.

A user who is not `active` also cannot *use* anything they already hold: every
session token, session cookie and API key naming them stops authenticating on
the next request (the request is treated as anonymous), and new API keys are
refused with `400 User is not active`. This is checked when the credential is
presented, against `users.tsv` as it is on disk now, so a status changed by
another process or by hand takes effect immediately too. It fails closed: a
status this server does not recognise (or none), and a user row that does not
parse, count as not active — such a row is still listed, with its stored
status, so it can be corrected through the status route below. A trusted
`X-DBBASIC-User-Id` header naming a non-active user is ignored the same way.
Credentials naming a user id with no row at all keep working (admin-minted
gateway sessions for unregistered ids are allowed) unless
`DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS=true`, which refuses them at presentation
as well as at minting.

### Account Status

Disable or re-enable one account. Same gate as the other `/identity/accounts`
routes (the admin token, or an admin-role session when
`DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`); `POST` and `PUT` are both
accepted, other methods are `405`. The only body field is `status` (`active`,
`disabled` or `pending`); a missing or unknown status, or any other field, is
`400`, an unknown account `404`. There is no `/admin/identity/...` alias.

```http
PUT /identity/accounts/{account_id}/status
Authorization: Token <admin-token>
Content-Type: application/json

{"status": "disabled"}
```

```json
{"status": "ok", "account": {"account_id": "acme", "status": "disabled", "...": "..."},
 "sessions_revoked": 3}
```

While an account is not `active`, every request from its users (users whose
`account_id` is that account) is refused on the next request: session tokens,
session cookies and API keys alike, checked on every request against
`accounts.tsv` as it is on disk (stat-cached), so a status written by hand or
by another process applies too. Its users cannot sign in, and no new API key
is minted for them (`400 Account is not active`). An account row that does not
parse, or a missing row for an account a user's row names, refuses its users
too, with `403 account_unusable` (see Route Enforcement).

- **Sessions** of its users, and sessions minted naming the account, are
  ended (marked revoked) when the account is disabled, so re-enabling does
  not bring them back; `sessions_revoked` says how many. A disable written
  outside this route ends each session when it is next presented.
- **API keys** are kept. They are refused while the account is disabled and
  work again, unchanged, when it is re-enabled: deleting them would break the
  customer's integrations for good over a mistaken or temporary disable. To
  take a key away, revoke it (`DELETE /identity/users/{user_id}/api-keys/{key_id}`)
  or disable the user.
- **Re-enabling** (`{"status": "active"}`) revokes nothing: users sign in
  again and their keys work again. No session is restored.
- The admin token, and admins who are not in the account, are not affected.
  An admin-role user who is a member is refused like any member, as a
  disabled admin user is.

Each success writes one ops `auth` line (`GET /admin/ops?kind=auth&identifier={account_id}`):
event `account_status_set`, the account as `identifier`, the acting admin as
`user_id` and `auth_method` (`admin_token` or `admin_session`), and label
`status=... sessions_revoked=N`. The CLI does the same without the ops line:
`python object_identity_cli.py disable-account --account-id acme` and
`enable-account --account-id acme`.

The status is written before the sessions are ended. If they cannot be ended
(for example `sessions.tsv` cannot be written), the account stays disabled,
its users are still refused on every request, and the answer is `500`, never
`ok` (the CLI exits 1):

```json
{"status": "error", "code": "account_sessions_not_ended", "account_id": "acme",
 "account_disabled": true, "error": "Account acme was disabled, but ..."}
```

Fix the sessions file and disable the account again, which retries, before
re-enabling it. That failure is logged as `account_sessions_not_ended`.

Not for unpaid bills: a billing lapse is the account's subscription being
removed, which stops `subscription:` rules matching on the next request and
still lets the customer sign in to pay. See "Disabling an account, and a
billing lapse" in [permissions-model.md](permissions-model.md), and "Account
Subscriptions" below for the route that does it.

### Account Subscriptions

Replace one account's subscriptions: the supported way for an operator or a
billing integration to change what an account pays for. Same gate as
"Account Status" (the admin token, or an admin-role session when
`DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`); `POST` and `PUT` are both
accepted, other methods are `405`; there is no `/admin/identity/...` alias.

```http
PUT /identity/accounts/{account_id}/subscriptions
Authorization: Token <admin-token>
Content-Type: application/json

{"subscriptions": ["pro", "team"]}
```

```json
{"status": "ok", "account": {"account_id": "acme", "subscriptions": ["pro", "team"], "...": "..."},
 "before": ["pro"], "after": ["pro", "team"], "changed": true}
```

The body's only field is `subscriptions`, the whole list (not a delta, so a
retry is harmless); `[]` removes them all, which is how a billing lapse is
recorded. It must be a JSON list of at most 64 names, each 1-64 characters:
a letter or digit, then letters, digits and `_ . : @ + -` (no spaces or
commas), with no name twice. Anything else, a missing field or any other
field is `400` and changes nothing; an unknown account is `404`; an account
row that does not parse is `400` ("fix it by hand") and nothing is written.
The file is written atomically (a temporary file renamed over
`accounts.tsv`); if it cannot be written the answer is
`503 identity_store_unavailable` and the file is as it was. Rows of other
accounts, including ones that do not parse, are kept as they are. A
duplicated row for the account is rewritten in full, every copy.

Nothing is revoked or ended. Sessions read the account's row on every
request, so every signed-in member has the new list on their next request
and nobody is signed out. A member's session has their own `subscriptions`
(on their user row) plus the account's, without duplicates, so taking a name
off the account does not take it from a user who holds it on their own row;
a session minted with explicit `subscriptions` keeps only those of them the
user still holds. API keys never carry the account's subscriptions (only the
user's own), so this route does not change what a key can do.

Every call that reaches the store writes one ops `auth` line, also from the
CLI and from code calling `object_identity.set_account_subscriptions`
directly: event `account_subscriptions_set`, the account as `identifier`,
the actor as `user_id` and `auth_method` (`admin_token`, `admin_session`,
`cli`, or what the caller passes), `before` and `after` lists, `changed`, and
label `before=... after=...`. The ops log keeps the last 5000 lines; copy
them elsewhere if billing needs a longer audit trail. The CLI:
`python object_identity_cli.py set-account-subscriptions --account-id acme
--subscriptions pro,team` (`--subscriptions ""` removes them all).

### User Status, Roles And Offboarding

Admin-gated writes to one user, with the same gate as the other
`/identity/users` routes (the admin token, or an admin-role session when
`DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`). `POST` and `PUT` are both accepted.
Unknown body fields are rejected with `400`, unknown users return `404`, other
methods `405`. Each success writes one `auth` line to the ops log
(`GET /admin/ops?kind=auth&identifier={user_id}`): event `user_status_set`,
`user_roles_set` or `user_offboarded`, the target as `identifier`, the acting
admin as `user_id` and `auth_method` (`admin_token` or `admin_session`), and a
`label` with what changed and what was revoked.

```http
PUT /identity/users/{user_id}/status
Authorization: Token <admin-token>
Content-Type: application/json

{"status": "disabled"}
```

```json
{"status": "ok", "user": {"user_id": "u_7", "status": "disabled", "...": "..."},
 "sessions_revoked": 2, "api_keys_revoked": 1}
```

Moving a user to any status other than `active` revokes every session they
hold and deletes every API key. Refusal at presentation (above) is what locks
them out; the revocation is so that re-enabling (`{"status": "active"}`, which
revokes nothing) restores the person and not their old tokens — they sign in
again and mint new keys.

```http
PUT /identity/users/{user_id}/roles
Authorization: Token <admin-token>
Content-Type: application/json

{"roles": ["member"]}
```

```json
{"status": "ok", "user": {"user_id": "u_7", "roles": ["member"], "...": "..."},
 "sessions_revoked": 1}
```

Replaces the user's roles. Sessions and API keys both see the change on the
next request: they read the user's roles from `users.tsv` each time (see
"When a role change, disable or delete takes effect" in
[permissions-model.md](permissions-model.md)). Granting a role revokes nothing
and applies without a new sign-in. Removing one also revokes every session of
this user that was minted holding it, as it did before roles were read live.

```http
POST /identity/users/{user_id}/offboard
Authorization: Token <admin-token>
Content-Type: application/json

{"clear_roles": true, "reason": "left the company"}
```

```json
{"status": "ok", "user": {"user_id": "u_7", "status": "disabled", "roles": [], "...": "..."},
 "sessions_revoked": 2, "api_keys_revoked": 1, "roles_cleared": ["staff"]}
```

One step: disable, revoke every session and API key, and with `clear_roles`
(default `false`) empty the roles in the same write. `reason` (optional) is
recorded in the ops line. Idempotent — a second call succeeds and revokes
nothing. Not touched: the password credential (a disabled user cannot log in
with it), the user's own provider service keys, and roles granted through the
permission policy's `user_roles` map (edit the policy for those). These routes
have no `/admin/identity/...` alias; the aliases stay read-only apart from
passwords. The ops log is bounded (newest 5000 rows), so it is an operations
trail, not a permanent audit record.

### User Passwords

Users can have one password credential for browser/password login. Hashes are
stored separately from user records under `data/identity/credentials.tsv`
(scrypt, owner-only file permissions), so user payloads never include
credential material. Both routes are admin gated (the admin token, or an
admin-role session when `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`), and the
admin alias form works through the reverse proxy for Scroll:

```http
POST /identity/users/{user_id}/password
POST /admin/identity/users/{user_id}/password
Authorization: Token <admin-token>
Content-Type: application/json
```

```json
{"password": "at least 8 characters"}
```

Response returns only `user_id`, `operation` (`created` or `replaced`),
`updated_at` and `sessions_revoked` — never the password or hash. `DELETE` on
the same paths removes the credential (`{"status": "ok", "user_id": ...,
"removed": true|false}`):

```http
DELETE /identity/users/{user_id}/password
DELETE /admin/identity/users/{user_id}/password
Authorization: Token <admin-token>
```

Unknown users return `404`. Passwords must be 8 to 1024 characters.

Setting, replacing or removing a password ends every session the user holds,
whoever was signed in with the old password included, at once and whether or
not enforcement is on. The same holds for the CLI (`set-password`,
`remove-password`) and the reset link; it is done where the password is
written, so every path does it. One exception: an admin changing or removing
their **own** password with their own session (`Authorization: Bearer` or the
session cookie) keeps that one session and loses the others. With the admin
token, or for another user, every session ends. Removing a password that was
not set ends nothing.

API keys are not touched: a key is a separate credential, and the reset link
leaves keys alone too. If the account may be compromised, also revoke its keys
(`DELETE /identity/users/{user_id}/api-keys/{key_id}`) or disable the user
(`PUT /identity/users/{user_id}/status`, or `POST .../offboard`), which ends
sessions and deletes keys.

If the password is written but the sessions cannot be ended (for example
`sessions.tsv` cannot be written), the answer is `500` and never `ok`:

```json
{"status": "error", "code": "password_sessions_not_ended", "user_id": "u_7",
 "password_changed": true, "error": "The password for user u_7 was changed, but ..."}
```

The new password stays in force (rolling back would restore the old one);
fix the sessions file and send the request again, which retries the
revocation, or disable the user. Ops events (`GET /admin/ops?kind=auth`):
`user_password_set` (label `operation=... sessions_revoked=N`),
`user_password_removed`, and `user_password_sessions_not_ended` on that
failure, each with the target as `identifier` and the acting admin as
`user_id`.

### Identity Sessions

The server can mint scoped subject tokens for Scroll, gateways, or controlled
apps. Sessions are stored under `data/identity/sessions.tsv`. Only token hashes
are written to disk; the raw token is returned once at creation time.

Create a session:

```http
POST /identity/sessions
Authorization: Token <admin-token>
Content-Type: application/json
```

```json
{
  "user_id": "7",
  "account_id": "acme",
  "roles": ["sales"],
  "subscriptions": ["pro"],
  "label": "scroll desktop",
  "ttl_seconds": 86400
}
```

Response:

```json
{
  "status": "ok",
  "session": {
    "session_id": "9d4fe8bd-6859-43ef-8f83-f7063c54f7bc",
    "user_id": "7",
    "account_id": "acme",
    "roles": ["sales"],
    "subscriptions": ["pro"],
    "label": "scroll desktop",
    "created_at": "2026-06-30T18:00:00Z",
    "expires_at": "2026-07-01T18:00:00Z",
    "revoked_at": null,
    "active": true
  },
  "token": "returned-once"
}
```

If `user_id` already exists in `data/identity/users.tsv`, omitted `account_id`,
`roles`, and `subscriptions` are filled from the registered user and account.
This lets Scroll or a login gateway mint a session without duplicating policy
metadata in every request. If `DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS=true`, the
server rejects sessions for unknown users.

For a registered user the roles, subscriptions and account in this response
are not the last word: on every request the session has the user's current
roles, account and subscriptions (when `roles` and `subscriptions` were both
omitted), or the `roles` and `subscriptions` it was minted with less any the
user no longer has, and its account only while the user is still in it (when
either was given, so a narrowed session stays narrow and never exceeds the
user). A session for a user id with no row keeps the values given here.
`GET /identity/session` and `GET /identity` show the values in effect now.

For a non-admin login gateway or local trusted client, the current-session route
can mint a session for an existing active user when
`DBBASIC_ENABLE_SESSION_LOGIN=true`:

```http
POST /identity/session
Authorization: Token <session-login-token>
Content-Type: application/json
```

```json
{
  "user_id": "7",
  "label": "scroll desktop",
  "ttl_seconds": 86400
}
```

This route always requires the user to exist in `data/identity/users.tsv`.
It also requires `DBBASIC_SESSION_LOGIN_TOKEN`; this token is separate from the
admin token so a login gateway can mint sessions without broad admin access.
It accepts only `user_id`, `label`, and `ttl_seconds`; caller-supplied
`account_id`, `roles`, or `subscriptions` are rejected. The session subject is
loaded from the registered user and account so a login request cannot grant
itself stronger permissions. This is a session-mint primitive, not password
authentication.

### Password Login

For direct password authentication, the same route accepts a credential login
when `DBBASIC_ENABLE_PASSWORD_LOGIN=true`. No `Authorization` header is
required; the password is the credential:

```http
POST /identity/session
Content-Type: application/json
```

```json
{"email": "alice@example.com", "password": "correct horse battery"}
```

The body must contain exactly one of `email` or `user_id`, plus `password`, and
may include `label` and `ttl_seconds`. Role, account, and subscription
overrides are rejected. The password is verified against the scrypt hash in
`data/identity/credentials.tsv` set through the password routes above. Email
matching is case-insensitive and must resolve to exactly one active user.
Addresses are compared by their Unicode NFKC form, case folded, so a lookalike
spelling (fullwidth letters, ligatures, a combining accent) finds the same
user. A user whose stored address matches the typed one ignoring case only is
preferred, so two users stored before this folding, under addresses that now
fold together, each still sign in with their own spelling. Stored addresses
are not rewritten. Mixed-script lookalikes (a Cyrillic letter for a Latin one)
are different addresses: telling them apart needs the Unicode confusables
table, which is out of scope.

Success returns `201` with the same session-plus-one-time-token shape as other
session mints. Any failure — unknown user, wrong password, disabled user or
account — returns a uniform `401 Invalid credentials` after a short fixed
delay, so callers cannot probe which accounts exist. The global rate limiter
also applies. Password login being enabled counts as a non-admin identity path for
permission enforcement readiness, whether or not any user exists yet (a
one-click box has none until its owner completes `/setup`).

Repeated failures lock the identifier: after
`DBBASIC_LOGIN_LOCKOUT_ATTEMPTS` failed attempts (default 5) within
`DBBASIC_LOGIN_LOCKOUT_WINDOW_SECONDS` (default 900), further attempts —
even with the correct password — return `429 Too many failed attempts` (the
browser form redirects to `/login?error=locked`). A successful login resets
the count; the lock clears on its own when the window passes. Locked attempts
are recorded as `login_locked` ops events rather than new failures, so
hammering a locked identifier does not extend the lock. Set attempts to `0`
to disable. The identifier is counted the way sign-in matches it: surrounding
spaces trimmed, Unicode NFKC normalised and case folded, so every spelling of
one address (lookalike forms included) shares one
count, and the login and reset events are recorded in that form. The counters
are the `login_failed` rows in the ops event feed —
`GET /admin/ops?kind=auth&identifier=...` (with the folded identifier) shows
exactly why an identifier is locked.

When the lockout cannot read the ops log, sign-in goes ahead without the
count (it fails open, so a broken ops log does not stop everyone signing in),
and the operator is told: an `ERROR` in the server log and on stderr, and in
`data/logs/object_server/log.tsv`, at most once every five
minutes (each counts the attempts let through since the one before), and an
alert in `GET /admin/status` `alerts` until a read works again, which is
logged once as working again.

List sessions:

```http
GET /identity/sessions
Authorization: Token <admin-token>
```

Revoke a session:

```http
DELETE /identity/sessions/{session_id}
Authorization: Token <admin-token>
```

Inspect the current session with a session token:

```http
GET /identity/session
Authorization: Token <session-token>
```

Revoke the current session with the same token:

```http
DELETE /identity/session
Authorization: Token <session-token>
```

The current-session route does not accept the admin token as a user session.
It is for Scroll, app clients, and login gateways that need a stable non-admin
session lifecycle.

### Session Cookies

Browser clients can present the session token in a `dbbasic_session` cookie
instead of an `Authorization` header. Cookie tokens resolve to the same
session subject for permission checks, `/identity`, and the current-session
routes. An `Authorization` header always takes precedence over the cookie,
and the admin token is never accepted from a cookie.

Cookie-authenticated non-GET requests are checked against the request origin:
when an `Origin` (or `Referer`) header is present and its host does not match
the request `Host`, the request is rejected with
`403 Cross-origin cookie request rejected`. Together with `SameSite` cookie
attributes set at login, this is the server's CSRF posture for cookie
sessions. Header-authenticated requests are not origin-checked.

### Browser Login Pages

When `DBBASIC_ENABLE_PASSWORD_LOGIN=true`, the server serves a built-in
browser login flow:

```http
GET /login
GET /login?next=/dashboard
POST /login            (application/x-www-form-urlencoded: email, password, next)
POST /logout
```

`GET /login` renders a minimal HTML sign-in form; an active session redirects
away instead of re-rendering. `POST /login` verifies the password, mints a
session, sets the `dbbasic_session` cookie (`HttpOnly`, `SameSite=Lax`,
`Path=/`, `Secure` unless `DBBASIC_COOKIE_SECURE=false` for plain-HTTP local
development), and redirects with `303` to the sanitized `next` path
(same-origin absolute paths only; anything else falls back to `/`). Failures
redirect back to `/login?error=1` after the same fixed delay as JSON password
login, without revealing whether the email exists. JSON bodies are rejected;
API clients should use `POST /identity/session`. `POST /logout` revokes the
cookie session, clears the cookie, and redirects to `/login`. The login and
logout routes never accept or mint admin tokens.

### Self-Service Signup

Off by default. `DBBASIC_ENABLE_SIGNUP=true` opens it, and
`DBBASIC_ENABLE_PASSWORD_RESET=true` opens password reset (useful on its own
for operator-created users). Both are browser forms beside `/login`:

```http
GET  /signup                  form: email (no password, no name)
POST /signup                  -> 303 /signup?sent=1
GET  /verify?token=...        form: optional name, password, "Confirm my email"
POST /verify                  (token, password, name) -> sets them, signs the new user in, 303 to
                              DBBASIC_AUTH_LANDING_PATH (default /)
GET  /reset                   form: email
POST /reset                   -> 303 /reset?sent=1
GET  /reset/confirm?token=... form: new password
POST /reset/confirm           (token, password) -> 303 /login?reset=1
```

Signup refuses to run (`403` page, reasons listed under `capabilities.identity`
in `GET /admin/status` as `signup_blockers`) until all of these hold:

- `DBBASIC_ENABLE_PASSWORD_LOGIN=true`, or a new user could never sign in;
- permission enforcement is on, or a stranger's account would not be limited
  to their own data;
- no permission rule gives the `registered` principal anything without a
  collection, object or row filter. The starter policy used to carry one
  ("signed-in users can read and run objects") and boxes that started from it
  still do: right for invited users, wrong once anyone with an email address
  is "registered";
- email can go out: `DBBASIC_SMTP_MODE` configured, the `app-email` package
  installed, and the `email_enabled` feature flag not off;
- `DBBASIC_PUBLIC_URL` is this server's `https://` address. Emailed links are
  built from it, never from the request's `Host` header, which would let
  anyone aim a reset link at their own domain.

Reset needs the same except the policy and enforcement checks.

What happens:

- An address is refused at signup, setup and reset when it has a control
  character or an invisible format character (zero-width space or joiner, a
  bidi override or isolate, a soft hyphen, a byte order mark). An address whose
  NFKC case-folded form is an existing user's is that user's address: signup
  answers as it does for a taken address and makes no second user.
- A signup creates its own account and a user with status `pending`, with no
  password and no name, which, like `disabled`, cannot sign in or hold a
  session. The form takes neither because a stranger could type someone
  else's address with a password or name of their own: the owner who clicked
  the link would have confirmed the stranger's login. The mailbox holder
  chooses both on the page the emailed link opens, and only then is the user
  `active`. A confirm link only ever completes a pending user: it never
  changes the password of an account already in use. Signing up again for an
  address that has not confirmed sends a fresh link (and retires the old one).
  A password posted to `/signup` anyway is ignored. Signing in to a pending
  user fails like any wrong password; the login page points at the emailed link.
- Links are single use, expire (confirmation 48 hours, reset 1 hour), and a
  new link retires the previous one. A link is bound to the user's password
  as it was when the link went out: once that password is set or removed, by
  anyone, the link no longer works (rows written before this binding are
  refused too). Only their SHA-256 is stored, in
  `data/identity/email_tokens.tsv` (owner-only). Used and expired rows are
  dropped on every write, so the file holds at most one row per user and
  purpose.
- Opening a link only shows a form; the `POST` uses it. Mail scanners open
  links by themselves and must not confirm an address or reset a password.
- The server's own pages send `<meta name="referrer" content="strict-origin">`:
  only the origin ever goes in a `Referer`, so the `?token=` in `/verify` and
  `/reset/confirm` links never leaks. (`no-referrer` made browsers send
  `Origin: null` with a form post, which the same-origin check refuses.)
- `DBBASIC_AUTH_LANDING_PATH` sets where a browser goes after confirming an
  address, and after a password sign-in that had no `next`: a path on this
  site starting with a single `/`, default `/`. A value that is not such a path
  is ignored and listed in `signup_blockers`.
- The forms never say whether an address has an account. A signup for a taken
  address emails that address "you already have an account" with sign-in and
  reset links; a reset for an unknown address sends nothing. Both answer the
  form the same way as the ordinary case. A reset request for an address that
  may not have a link (unknown, or a disabled user) also does the same work
  before answering: it counts against the address's hourly limit, makes and
  hashes a token, looks up the password state and rewrites the token file, but
  stores no row and queues no email. The email for a real request is queued
  after the answer has been sent; if queueing fails the answer is unchanged and
  the event `password_reset_mail_failed` is logged.
- A reset sets the new password, revokes every session the user had, and ends
  the login lockout's run of failures. Disabled users are never sent a link.
  If the password is saved but the sessions cannot be revoked, the page says
  so with a `500` (event `password_reset_sessions_not_ended`) instead of
  redirecting as if it worked.
- Limits, all failing closed: 5 signups and 10 reset requests per IP per hour,
  and 3 emails per address per hour. Cross-site form posts are refused.

Ops events (`GET /admin/ops?kind=auth`): `signup_created`, `signup_pending`,
`signup_exists`, `email_verified`,
`password_reset_requested`, `password_reset`, `password_reset_mail_failed`.

Session tokens normally only supply the active subject used by permission
checks. Admin-token gates remain admin-token-only by default. When a deployment
sets `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`, active sessions whose subject
has one of the policy admin roles can pass the same admin gate. The explicit
source-write gate is still separate and must also be enabled for source update
or rollback routes.

## Permissions Policy

The public server now has a persisted permission policy shape. The endpoints are
admin-gated while broader login and account management mature.

```http
GET /permissions/policy
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "policy": {
    "access_mode": "role_based",
    "roles": {},
    "user_roles": {},
    "rules": [],
    "admin_roles": ["admin", "superuser"]
  }
}
```

When the policy file cannot be loaded (it does not parse, names an unknown
access mode, or cannot be read), the admin token still gets a `200` it can use
to repair the file, never a `500`:

```json
{
  "status": "ok",
  "policy": null,
  "error": "Permission policy is invalid: Permission policy file contains invalid JSON",
  "raw": "{ broken",
  "raw_truncated": false
}
```

`error` is the parse or read error. `raw` is the file's text, at most the
first 64 KB (`raw_truncated` is `true` when more follows); it is left out
when the file cannot be read at all (a directory in its place, no
permission). A caller without the admin token never gets this body: it is
refused as before (`401`/`403`, or `503` `permission_policy_unavailable`
without detail). Fix the file with `PUT /permissions/policy`.

Update:

```http
PUT /permissions/policy
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "policy": {
    "access_mode": "role_based",
    "roles": {"sales": {"label": "Sales"}},
    "user_roles": {"7": ["sales"]},
    "rules": [
      {
        "effect": "allow",
        "principal": "role:sales",
        "actions": ["read"],
        "collection": "contacts",
        "row_filter": {"owner_id": "$user_id"}
      }
    ],
    "admin_roles": ["admin"]
  }
}
```

The policy is stored under `data/permissions/policy.json`. Missing policy files
load as a conservative `role_based` policy with no grants.

A saved policy is held to DRON (`dron/dron-policy.schema.json`). A policy
with an unknown key on the policy or on a rule, an unknown effect, action,
principal form, row-filter operator or `$`-variable, a value of the wrong type
or a `valid_from`/`expires_at` that does not parse is refused with `400`
before anything is written, naming each mistake:

```json
{
  "status": "error",
  "error": "Permission policy refused, nothing was saved: rule 1: unknown key 'rowfilter' (did you mean 'row_filter'?). A saved policy is held to DRON (dron/dron-policy.schema.json, docs/dron.md).",
  "problems": [
    {"index": 1, "package": null, "key": "rowfilter",
     "message": "unknown key 'rowfilter' (did you mean 'row_filter'?)"}
  ]
}
```

`index` is the rule's position (`null` for a key of the policy itself) and
`package` its package tag. A rule the stored policy already holds, read the
same way, is not judged again, so the document `GET` returned saves back
unchanged, except while the stored file has a serious finding (below): a save
that still holds that rule in the form the engine reads it today (the widened
form) is refused with `400`, `problems` listing the findings (indexed as in the
stored file, with `today` and `fix`), until the same save fixes or removes the
rule. Non-serious findings never block a save. A policy the engine itself cannot read is refused with `400`
and `error` only, as before.

A save that changes how the rules combine (`"combining"`, `legacy` to
`dron-1` or back; a policy without the key is `legacy`) is held until the
operator confirms a report of what the switch changes (DRON decision A1). The
first `PUT` writes nothing and answers `409`:

```json
{
  "status": "error",
  "code": "combining_switch_unconfirmed",
  "error": "Saving this policy switches rule combining from legacy to dron-1: read the report and send it back confirmed (confirm_combining: combining_report_hash). ...",
  "combining_report": {
    "from": "legacy",
    "to": "dron-1",
    "owner_fallback": "removed",
    "text": "Switching to dron-1: the owner fallback is removed, ...",
    "losses": [
      {"collection": "notes", "action": "update", "rows": 41, "owners": 9}
    ],
    "suggested_rules": [
      {"effect": "allow", "principal": "owner", "actions": ["update"], "collection": "notes",
       "reason": "owners keep what the legacy owner fallback gave them on their own rows"}
    ],
    "truncated": [],
    "checks": 1230,
    "judged_with": "Each owner is judged with the roles the policy file gives them, ...",
    "write_limiting_rules": ["allow role:support read,update on collection tickets (fields status)"]
  },
  "combining_report_hash": "sha256:..."
}
```

`losses` lists, per collection and action (`read`, `update`, `delete`), the
rows on the box whose owner may do it today and may not under `dron-1` with
the rules being saved, and how many owners that is: every grant the owner
fallback makes that no rule replaces. `suggested_rules` proposes the `owner`
rule per collection that would give them back (a package that refuses its
owners on purpose wants none). A collection is read up to 2,000 rows
(`truncated` names any cut short). `write_limiting_rules` names the allow
rules whose field lists start bounding writes (docs/permissions-model.md).
For a switch back to `legacy` the report says `"owner_fallback": "restored"`
and carries only `from`, `to` and `text`.

To switch, send the same policy again with the hash beside it, not inside it:

```json
{"policy": {"...": "...", "combining": "dron-1"}, "confirm_combining": "sha256:..."}
```

The hash covers the report and the policy being saved, as it will be
stored (rules, access mode, combining, roles), so a hash shown for one
policy never saves another, even one whose report reads the same. A hash
that is not the current one (rows or the policy changed since, or a typo)
is refused with the same `409` and a fresh report. The report is built off
the request loop.

Saves are serialised: every writer of `policy.json` (this route, a package
install or upgrade, a package or backup restore, the CLI) holds one lock
across its read-check-write, in the process and, through
`data/permissions/.policy.json.lock`, across processes, and writes through
a unique temp file it fsyncs and renames. Two saves at once both succeed,
one after the other; the file is always one whole policy. A package
restore checks its confirmed policy difference again under that lock and
answers `409` when a save landed in between. A save that keeps the
mode asks nothing. Editing the file by hand skips the question: a stored
`dron-1` file is read as written.

The stored file is read as it always was, mistakes included; they are
reported, not refused: `policy.findings` in `GET /permissions/status`,
`findings` in `GET /permissions/unshipped`, and an `/admin/status` alert. A
finding:

```json
{
  "index": 0,
  "package": null,
  "key": "rowfilter",
  "message": "unknown key 'rowfilter' (did you mean 'row_filter'?)",
  "serious": true,
  "today": "the engine ignores this key, so this allow applies to every row, not only the rows the filter was meant to pick; this rule applies more widely than written; set DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS to stop applying it",
  "fix": "rename it to 'row_filter' and save the policy",
  "applied": true
}
```

`serious` is `true` when the mistake makes the policy allow more than written.
`applied` is present only on a serious finding about an allow rule: `true`
while the engine applies the rule as it reads it, `false` (and `today` ends
"this rule is not applied") while `DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS`
is on and the rule grants nothing (docs/permissions-model.md).

## Permissions Status

Scroll and operators can inspect whether the active identity and permission
configuration is ready for enforcement:

```http
GET /permissions/status
Authorization: Token <admin-token>
```

Response:

```json
{
  "status": "ok",
  "permissions": {
    "enforcement_enabled": false,
    "enforcement_requested": false,
    "enforcement_blocked": false,
    "allow_unready_enforcement": false,
    "audit_enabled": true,
    "mode": "audit",
    "trusted_headers_enabled": false,
    "require_known_identity_users": true,
    "admin_token_configured": true,
    "session_login_enabled": true,
    "session_login_token_configured": true
  },
  "identity": {
    "accounts": {"count": 1, "active": 1, "disabled": 0},
    "users": {"count": 3, "active": 3, "disabled": 0},
    "sessions": {"count": 2, "active": 1, "revoked": 1}
  },
  "policy": {
    "valid": true,
    "policy_file_exists": true,
    "access_mode": "role_based",
    "combining": "legacy",
    "rules_count": 4,
    "allow_rules": 3,
    "deny_rules": 1,
    "require_rules": 0,
    "findings": []
  },
  "readiness": {
    "can_enable_enforcement": true,
    "blockers": []
  },
  "warnings": []
}
```

`policy.findings` lists the DRON mistakes in the stored policy file the engine
reads loosely (see Permissions Policy above), each with what it does today and
how to fix it; every `serious` one also gets a line in `warnings`.

This endpoint is intentionally read-only. `DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true`
turns enforcement on, always: `enforcement_enabled` equals
`enforcement_requested`, and `mode` is `enforced`. Readiness is advisory and
never switches enforcement off (it used to, and the box then served every
request unenforced). `enforcement_blocked` is deprecated and always `false`;
`allow_unready_enforcement` reports a `DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT`
setting that no longer does anything. Both are kept for one release.

Readiness lists what would hurt with enforcement on. It currently checks for an admin recovery token, a readable identity
store, a valid policy, and an available non-admin identity path for
identity-gated modes. A `role_based` policy with no allow grants is not a
blocker: enforced, it denies every non-admin request (the admin token still
works), and `warnings` says so. The accepted identity paths are trusted
proxy headers, guarded session login for existing users, password login
(`DBBASIC_ENABLE_PASSWORD_LOGIN=true`, with or without users yet: the first
one arrives through `/setup`, signup or the admin token), an already-active
DBBASIC session, or a configured identity source (a valid
`DBBASIC_IDENTITY_VERIFY_URL`, reported as `permissions.identity_source_configured`;
an invalid URL does not count and nothing is fetched at startup).

## Permissions Check

Scroll and admin tools can ask the server to evaluate one permission decision.
This is useful for previewing draft rules and for future "test as role" screens.

```http
POST /permissions/check
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "subject": {
    "user_id": "7",
    "account_id": "customer-acme",
    "roles": ["sales"],
    "subscriptions": ["pro"]
  },
  "action": "read",
  "collection": "contacts",
  "object_id": null,
  "record": null
}
```

If the request includes a `policy` object, the server evaluates against that
inline policy without saving it. Otherwise it evaluates against the persisted
policy. The optional `now` field accepts an ISO timestamp for previewing
temporary access windows.

When the request names an `object_id`, the answer is the decision the object
routes' gate makes, from the same function: the collection is read out of
the id (`tools_export` is checked under `tools`) and a `collection` in the
request is not used, and a user object `u_<id>_<name>` is decided as
[permissions-model.md "Access Modes"](permissions-model.md#access-modes) and
"Sharing" describe -- no collection rule and no access mode opens it to a
non-owner. Earlier releases answered such a request from the collection the
caller named and could say `allowed` where the route refused. A non-owner
subject asking about a user object gets the owner rule's answer, as the
route gives it: `allowed: false`, `"code": "not_found"`, `http_status` 404,
unless the owner [shared the object](#sharing-a-user-object) with that
subject for what is asked.

An optional `"method"` (`GET`, `POST`, `PUT` or `DELETE`; anything else is
`400`) beside `object_id` asks about one call. It matters only for a shared
user object: with it the answer is the one that call would get; without it
the answer is for the `action` alone, and `GET` and `POST` are both checked
as `execute`.

Response:

```json
{
  "status": "ok",
  "decision": {
    "allowed": true,
    "reason": "sales reps only see own contacts",
    "code": "allowed",
    "http_status": 200,
    "row_filter": {"owner_id": "$user_id"},
    "fields": null,
    "denied_fields": []
  }
}
```

When a paid entitlement is missing, the decision can include:

```json
{
  "allowed": false,
  "reason": "subscription required",
  "code": "payment_required",
  "http_status": 402,
  "row_filter": {},
  "fields": null,
  "denied_fields": []
}
```

## Permissions Why

The operator can ask why a person would be allowed or refused an action, and
get the engine's own account of it (DRON owner decision A7). The design, and
what each part of the answer means, is
[permissions-model.md "Asking why"](permissions-model.md#asking-why-owner-decision-a7).

```http
POST /permissions/why
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "user": "alice",
  "action": "read",
  "collection": "invoices",
  "id": "inv1",
  "fields": ["total", "internal_notes"],
  "now": null
}
```

- Exactly one of `user` (a user id, read from this box's identity store as a
  session of theirs would carry it: roles, account, subscriptions, project
  grants and record shares) or `subject` (an explicit principal set, as for
  `POST /permissions/check`: `user_id`, `account_id`, `roles`,
  `subscriptions`, `project_ids`...; `{}` is an anonymous caller). A `user`
  the store has no row for is `404` `"code": "user_not_found"`; name such a
  person with `subject`.
- `action` (required): one of the policy's actions (`read`, `create`,
  `update`, `delete`, `execute`, ...). `collection` (required). `id`
  (optional): a record, read from storage; one that does not exist is `404`.
  `fields` (optional): the fields to report on; without it, every field the
  schema declares and any the record holds. `now` (optional): an ISO time,
  for rule windows.
- Any other key is `400`, so a misspelt `id` is not silently a question
  about the whole collection.

Response (abridged):

```json
{
  "status": "ok",
  "question": {"action": "read", "collection": "invoices", "id": "inv1", "fields": null, "now": null},
  "subject": {"user_id": "alice", "account_id": "acme", "roles": [], "subscriptions": [],
              "authenticated": true, "shared_records": {}, "from": "identity_store"},
  "identity": {"found": true, "usable": true, "refused_because": [], "identity_source": null},
  "caveats": ["This answer uses all of the user's current roles and subscriptions. ...",
              "An API key carries the user's own subscriptions, not their account's, ..."],
  "enforcement": {"mode": "enforced", "applied": true, "note": "..."},
  "decision": {"allowed": true, "reason": "...", "code": "allowed", "http_status": 200,
               "row_filter": {}, "fields": null, "denied_fields": ["internal_notes"]},
  "decided_by": "allow",
  "rule": {"id": "policy:3f9c0a1b2c4d", "index": 2, "step": "allow", "rule": {"effect": "allow", "...": "..."}},
  "combining": "legacy",
  "misses": [{"step": "deny", "rule_id": "policy:...", "rule_index": 1, "why": "principal"}],
  "require": {"consulted": true, "outcome": "passed",
              "fences": [{"rule_id": "policy:...", "rule_index": 0, "outcome": "met", "why": "row_filter_holds"}]},
  "fields": [
    {"name": "internal_notes", "rule_lists": "withheld_by_name", "schema": null,
     "outcome": "hidden", "because": "rule field lists: withheld_by_name"},
    {"name": "cost", "rule_lists": "allowed",
     "schema": {"level": "hidden", "matched": [], "default": "hidden", "combined_by": "default",
                "set_on_create": false},
     "outcome": "hidden", "because": "schema level: hidden"}
  ],
  "trace": {"effect": "allow", "decided_by": "allow", "steps": ["..."]},
  "record": {"id": "inv1", "found": true, "field_names": ["account_id", "cost", "id", "internal_notes"]}
}
```

`caveats` comes with every `user` answer: a session created with an explicit
roles or subscriptions list carries only that subset, and an API key carries
the user's own subscriptions but not their account's, so either may be
refused what the answer allows. It does not change the decision.

`decision` is exactly what `check_permission` returns for that subject,
action, collection and row; `trace` is `trace_to_dict`'s. The answer names a
row's fields, never their values.

Only the operator may ask: the admin token, or, with
`DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`, a session holding one of the
policy's admin roles, the same gate as `/permissions/policy`. Every other
caller, asking about anyone including themselves, gets the gate's `401`
(`403` when no admin token is configured). The route writes nothing and runs
no hook or handler. It answers with enforcement off too, and `enforcement`
says the decision is what the policy would decide. A policy that cannot be
read (one naming a `combining` mode the server does not know included) is `503`
`permission_policy_unavailable` with `error_detail`, as other admin reads that
need the policy answer. `GET` is `405`. There is no MCP tool for it: the MCP
catalog has no permission tools.

## Permission Route Enforcement

Permission policy checks can be applied to object and collection-record routes
when explicitly requested:

```text
DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true
```

Enforcement is always effective once requested; readiness problems reported
by `/permissions/status` never switch it off. A record or file by id that the
caller may not read answers `404` exactly like a missing one (the collection
itself is decided first, with the decision's own status). Denied route checks return the
`http_status`, `reason`, and `code` from the permission decision before object
source, state, logs, versions, execution, or collection-record data work runs.

Two refusals come from the state of the box rather than the policy, and only
while enforcement is on:

- `503` `{"code": "permission_policy_unavailable", "error": "Permissions are
  temporarily unavailable; the operator has been alerted."}` when the policy
  file is invalid or unreadable. Only an admin-token caller also gets
  `error_detail` (the parse error). An admin-token request whose policy load
  fails is decided against the built-in default policy instead, so it still
  reads, runs and can `PUT /permissions/policy` (a few admin reads that need
  the policy themselves answer the admin a 503 `permission_policy_unavailable`
  with `error_detail` until it is fixed: collection and schema listings and
  detail, collection change history, `GET /permissions/unshipped`, and search.
  Which names are collections depends on the policy's rules, so they are never
  guessed). `GET /admin/status` and `GET /permissions/status` answer `200`
  and report the problem: `alerts` leads with "Permission policy file is
  invalid: ..." (or "could not be read"), `permissions.policy.valid` is
  `false` with `error`, the mode stays `enforced`, and the `inventory` counts
  that need the policy (`collections`, `schemas`, `packages`) are `null` and
  listed in `inventory.unavailable` (absent when nothing is). `GET /permissions/policy` answers `200`
  with `policy: null`, `error` and `raw` (see above). An identity file
  (`users.tsv`, `sessions.tsv`, `api_keys.tsv`) that cannot be read answers
  the identity routes `503` `identity_store_unavailable`, with
  `error_detail` for the admin token only, never a `500`.
  WebDAV answers the same 503 rather than an empty folder, and `/api/feed`
  passes it through rather than an empty feed.
- `503` `{"code": "identity_store_unavailable", "retry_after": 2}` with a
  `Retry-After: 2` header when a request carries a session or API key and the
  identity store cannot be read. A request without a credential is anonymous
  and the policy decides.
- `403` `{"code": "account_unusable", "error": "This account can't be used
  right now. Contact the person who runs this server."}` when a request
  carries a session or API key of a user whose `account_id` names an account
  with no row in `accounts.tsv` (or there is no `accounts.tsv`), or whose
  account row does not parse, or who has several rows in `users.tsv` naming
  different accounts (or one naming none). Not enforced, such a credential carries no
  authority instead. Password sign-in for such a user answers the same `403`
  (after the right password; a wrong one is still `401 Invalid
  credentials`), the browser form redirects to `/login?error=account`, and
  `POST /identity/sessions` and `POST /identity/users/{id}/api-keys` answer
  it with `error_detail` for the admin token. Each refusal writes an
  `account_unusable` ops `auth` line (`identifier` the account, `user_id`,
  `auth_method`, label `reason=missing`, `reason=unparsed` or
  `reason=conflicting`; for `conflicting` the `identifier` is every account
  the rows name, comma-separated, `(none)` for a row naming none). Restore or
  fix the row, or remove the duplicate user row; nothing was ended. Users with
  no account are never affected, nor are duplicate rows that agree.

Audit-only mode records the same decisions without changing responses (it
serves exactly what no permission flag serves, admin gates included):

```text
DBBASIC_ENABLE_PERMISSION_AUDIT=true
```

Audit entries are written as JSON lines under:

```text
data/permissions/audit.jsonl
```

Trusted identity headers are off by default and should only be enabled behind a
trusted auth gateway or reverse proxy:

```text
DBBASIC_PERMISSION_TRUST_HEADERS=true
```

Supported headers are `X-DBBASIC-User-Id`, `X-DBBASIC-Account-Id`,
`X-DBBASIC-Roles`, and `X-DBBASIC-Subscriptions`.

Collection record read routes use the `read` action. Collection record write
routes use `create`, `update`, and `delete`. In enforcement mode the server
applies row filters before pagination, evaluates detail and write requests
against the selected record, blocks owner-changing updates that would escape the
allowed row filter, and redacts `fields` / `denied_fields` from returned
records. Audit-only mode can log write decisions, but it does not grant
mutation access without the admin token.

Operators and Scroll can read recent audit entries through an admin-gated
endpoint:

```http
GET /permissions/audit?limit=100
Authorization: Token <token>
```

Optional filters:

- `action`
- `object_id`
- `collection`
- `allowed=true|false`
- `enforced=true|false`

Response:

```json
{
  "status": "ok",
  "entries": [
    {
      "timestamp": "2026-06-29T00:00:00Z",
      "method": "GET",
      "object_id": "site_home",
      "collection": "site",
      "action": "execute",
      "enforced": false,
      "decision": {"allowed": false, "code": "forbidden"}
    }
  ],
  "count": 1
}
```

`collection` is the collection an object's id starts with (`site_home` in
`site`). A user object `u_<id>_<name>` is in no collection's scope, so its
entries carry `"collection": null`, whatever its owner named it, and a
`collection=` filter does not match them; filter by `object_id` instead.

The rules in the active policy that no installed package ships -- the
operator's own, plus anything an upgrade left in place because it could not
prove a package put it there -- are listed by a read-only, admin-gated
endpoint:

```http
GET /permissions/unshipped
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "rules": [
    {
      "index": 3,
      "state": "unaccounted",
      "package": "app-notes",
      "rule": {"effect": "allow", "principal": "registered", "actions": ["read"],
               "collection": "notes", "row_filter": {}, "denied_fields": [],
               "reason": "", "package": "app-notes"}
    }
  ],
  "count": 1,
  "policy_rules": 12,
  "installed_packages": ["app-notes"],
  "wide_rules": [],
  "findings": [],
  "warnings": []
}
```

`findings` lists the DRON mistakes in the stored policy file, by `index` and
`key`, exactly as `policy.findings` in `GET /permissions/status` does.

`state` is one of `operator`, `retracted`, `unaccounted`, `package_missing`;
`index` is the rule's position in `GET /permissions/policy`. A listed rule
that is wide (an allow for `registered` or `public` with no `collection` and
no `object_id`: it grants its actions on every object and collection) also
carries `"wide": "<one line>"`, and `wide_rules` lists every such rule in the
policy, listed or not, as `{index, package, why, rule}`. The starter policy
used to ship one; see "A wide rule left over from an older starter policy" in
[`permissions-model.md`](permissions-model.md). See "Package
Rules And Upgrades" in [`permissions-model.md`](permissions-model.md).

## Optimistic Concurrency (`_rev` / `If-Match`)

Record updates are last-write-wins by default. To make a read-then-write
safe against a concurrent writer, send back the `_rev` you read.

**Reading a rev.** A single-record read returns it as a **sibling** of
`record`, never a field inside it:

```json
{"status": "ok", "collection": "tasks", "record": {"id": "t1", "status": "open"},
 "_rev": "a1b2c3…"}
```

A list read returns a parallel **`revs` map**, keyed by record id, covering
exactly the rows in the returned window:

```json
{"status": "ok", "collection": "tasks",
 "records": [{"id": "t1", "status": "open"}, {"id": "t2", "status": "open"}],
 "count": 2, "total": 57, "limit": 100, "offset": 0,
 "revs": {"t1": "a1b2c3…", "t2": "d4e5f6…"}}
```

It is a map rather than a `_rev` on each row so the record shape stays a
contract: a rev must never collide with a schema field, and must never be
echoed back on write.

**Using one.** Send `If-Match: <rev>` (or an `expected_rev` body field) on
`PUT`. The rev is compared **inside the write lock**, before validation:

- match → the write proceeds
- mismatch → **409**, and nothing is written

```
PUT /collections/tasks/records/t1
If-Match: a1b2c3…

{"status": "assigned", "assigned_to": "agent-A"}
```

**Why it exists — the claim.** Two agents both read a task as `open` and
both write `assigned`. Without a precondition both succeed and whoever
lands second silently overwrites the first; both believe they hold it and
neither can tell. With `If-Match`, the second finds the row changed, gets a
409, re-reads, and moves on. The rev captures "the record I read is still
the record on disk", which necessarily includes every field — so no
per-field guard is needed.

Because the `revs` map ships with the list, an agent can find work and
claim it without re-reading each candidate first.

**Notes.**

- Omitting `If-Match` is still valid and still last-write-wins. The
  precondition is opt-in per write, never mandatory.
- The rev is computed over the **full stored record**, before any
  field-level permission trimming. A caller who cannot see a field still
  gets a rev that depends on it, which only ever fails closed: a partial
  update with `If-Match` is refused after any change to the row, a field
  its writer cannot read included, because the server cannot tell whether
  the edit depended on it. So a rev says "this row changed" and nothing
  else.
- The rev is an HMAC-SHA256 of the collection and the stored row under a
  key only this box holds, `<data dir>/record_rev/secret.key` (0600, made on
  first use, shared by every worker on the data dir). It cannot be computed
  or checked outside the box, so it cannot be used to test a guess of a
  hidden field, and no two rows share one. Until 2026-12 it was an unkeyed
  sha256 of the row, which let a caller who could see every other field of
  a row hash each candidate value of a hidden one and compare.
- Treat a rev as opaque: compare it for equality, send it back, never parse
  it or carry it to another box. It stays valid across restarts and package
  upgrades and rollbacks while the row is unchanged. The key is outside
  every backup (like the exchange signing key), so a backup restored on the
  same box keeps its revs, and one restored on a new box (or after the key
  file is deleted) changes every rev: each rev a client holds gets one `409`,
  and the re-read gives one that works. Copy the key file with the other
  deployment secrets to keep revs across a move. A rev repeats if a row
  returns to exactly an earlier stored state.
- **Upgrading from a version before 2026-12:** every rev changes once. A
  client holding a rev from before the upgrade gets one `409 conflict` on
  its next `If-Match`, re-reads, and carries on; nothing else is needed.
- `DBBASIC_ENABLE_CONCURRENCY=false` turns the feature off: preconditions
  are ignored (never a 409) and `revs` is omitted from list payloads.
- The server sets its own precondition on every `PUT` and `DELETE` of a
  record (and the file routes that change one: `DELETE /api/files/{id}`,
  WebDAV `PUT`, `MOVE`, `COPY` and `DELETE`), whatever the caller sends and
  whatever `DBBASIC_ENABLE_CONCURRENCY` says. Permission, the owner check,
  field permissions, relation `requires` and the pre-write hook are
  decided on the record as read before the write lock; if the record under
  the lock is not that one (someone else wrote it in between), the write is
  refused with the same **409** `"code": "conflict"`, nothing is written,
  and the error says `Record {collection}/{id} changed while this request
  was being checked; read it again and retry.` A retry is decided on the
  record as it now is, so it may then be refused for a different reason
  (a `403` if the record was given to someone else).

## Object List

```http
GET /objects?format=json
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "objects": [
    {
      "object_id": "basics_counter",
      "path": "basics/counter.py",
      "owner": "system"
    }
  ],
  "count": 1
}
```

Clients should accept either a top-level list or an object with an `objects`
field. New server code should prefer the object form above.

The admin token (or an admin session behind
`DBBASIC_ENABLE_SESSION_ADMIN_GATES`) lists every object. A signed-in
non-admin user whose user id is numeric -- a session, an API key, an
[identity source](permissions-model.md#identity-sources) user, or a trusted
header user -- gets the same shape filtered to their own `u_<id>_` objects
plus the system objects that declare `LISTED = True` at module level (none
do by default); `owner` is that user id string for their objects and
`"system"` for the rest. Another user's objects, and every system object that
has not said it is listed, are never shown. Listing is discovery only: it
changes nothing about who may run an object. Anonymous callers get `401`.

With [user object sharing](#sharing-a-user-object) on, a user's list also
holds the objects other users shared with them, each with
`"shared_methods": ["GET"]` (what they may call) and the owner's id in
`owner`; an owner's own shared objects, and for the operator every shared
user object, carry `"shared_with": ["2"]` (the user ids). An object with no
share has neither key.

## Admin Object Inspection

`/objects` remains the runtime surface: object execution and public object
routes live there. Scroll and operator dashboards should use the admin
inspection surface so staging can expose read-only object metadata without
opening broad object execution routes at the reverse proxy.

```http
GET /admin/objects
POST /admin/objects
Authorization: Token <token>
```

`GET` returns the same response shape as `GET /objects?format=json`.
`POST` is the admin/operator alias for `POST /objects`; it creates a new
object without requiring the reverse proxy to expose the broader runtime
`/objects` collection route. Creation still requires
`DBBASIC_ENABLE_SOURCE_WRITES=true` and the admin gate.

```http
GET /admin/objects/{object_id}
GET /admin/objects/{object_id}?metadata=true
GET /admin/objects/{object_id}?source=true&format=json
PUT /admin/objects/{object_id}?source=true
POST /admin/objects/{object_id}/execute
GET /admin/objects/{object_id}?state=true
GET /admin/objects/{object_id}?logs=true&format=json&limit=100
GET /admin/objects/{object_id}?logs=true&tail=100
GET /admin/objects/{object_id}?versions=true&limit=10
GET /admin/objects/{object_id}?version=1
GET /admin/objects/{object_id}?source_changes=true&limit=100
GET /admin/objects/{object_id}?changes=true&limit=100
GET /admin/objects/{object_id}?files=true
GET /admin/objects/{object_id}?file=report.txt
Authorization: Token <token>
```

If no inspection query is supplied, the server returns metadata. The admin
inspection surface never executes the object. `PUT ...?source=true` is the
admin/operator alias for source edits and uses the same
`DBBASIC_ENABLE_SOURCE_WRITES` plus admin gate as the runtime source update
route. `POST .../execute` is the admin/operator execution route and requires
the admin gate before running object code. It accepts a JSON body:

```json
{
  "method": "GET",
  "payload": {}
}
```

`method` may be `GET`, `POST`, `PUT`, or `DELETE`; `payload` must be a JSON
object and defaults to `{}`. Unsupported query flags return a 400 response so a
client cannot accidentally turn an operator view into an execution endpoint.

## Admin Changes

Scroll and operator dashboards can read a single normalized activity stream
instead of querying every changelog separately.

```http
GET /admin/changes?kind=file&object_id=site_home&limit=100&offset=0
Authorization: Token <token>
```

Supported filters:

- `kind`: `source`, `file`, `record`, or `package`
- `object_id`: source and file changes for one object
- `collection`: record changes for one collection
- `record_id`: record changes for one record
- `package_id`: package changes for one package
- `file`: file changes for one object-owned file

Response:

```json
{
  "status": "ok",
  "changes": [
    {
      "kind": "file",
      "change_id": "123e4567-e89b-42d3-a456-426614174000",
      "timestamp": "2026-01-01T00:00:00+00:00",
      "action": "file_update",
      "actor": "api",
      "summary": "File updated: reports/out.csv",
      "correlation_id": "123e4567-e89b-42d3-a456-426614174001",
      "target": {
        "object_id": "site_home",
        "file_name": "reports/out.csv",
        "file_size": 42
      },
      "change": {}
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false,
  "filters": {
    "kind": "file",
    "object_id": "site_home",
    "collection": null,
    "record_id": null,
    "package_id": null,
    "file": "reports/out.csv"
  }
}
```

Each entry keeps the original changelog payload under `change`. Clients should
render `kind`, `timestamp`, `actor`, `summary`, `target`, and
`correlation_id` first, then expand `change` for detail views.

## Admin File Inspection

Object-owned files live under the local runtime data directory:

```text
data/files/{object_id}/
```

The compatibility object route can still list or download one object's files,
but Scroll and operator dashboards should prefer the admin file inspection
surface so staging can expose read-only file posture without exposing broad
object execution routes.

```http
GET /admin/files
GET /admin/files?object_id=site_home
GET /admin/files?object_id=site_home&file=report.txt
GET /admin/files/{object_id}
GET /admin/files/{object_id}?file=report.txt
Authorization: Token <token>
```

`GET /admin/files` returns a paginated cross-object inventory:

```json
{
  "status": "ok",
  "files": [
    {
      "object_id": "site_home",
      "name": "report.txt",
      "size": 1200,
      "modified": 1760000000.0
    }
  ],
  "count": 1,
  "total": 1
}
```

Supported query parameters:

- `object_id` narrows the inventory to one object.
- `limit` defaults to `100` and is capped at `1000`.
- `offset` defaults to `0`.
- `file` downloads one object-owned file and requires an object id.

Read routes are admin-token gated. Write routes are additionally disabled unless
`DBBASIC_ENABLE_FILE_WRITES=true` is set. Public staging should leave file writes
off until permissions, quota, and review policy are intentionally enabled.

Create one object-owned file:

```http
POST /admin/files/{object_id}
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "name": "reports/monthly.txt",
  "content_base64": "aGVsbG8="
}
```

Overwrite an existing object-owned file:

```http
PUT /admin/files/{object_id}
Authorization: Token <token>
Content-Type: application/json
```

Delete one object-owned file:

```http
DELETE /admin/files/{object_id}?file=reports/monthly.txt
Authorization: Token <token>
```

Successful write responses return the file metadata, operation, and correlation
id:

```json
{
  "status": "ok",
  "message": "File created: reports/monthly.txt",
  "object_id": "site_home",
  "operation": "created",
  "file": {
    "object_id": "site_home",
    "name": "reports/monthly.txt",
    "size": 5,
    "modified": 1760000000.0
  },
  "correlation_id": "07fb51ef-1a0d-43dd-a82f-2ec756b7cd90"
}
```

`POST` rejects existing files with `409`. `PUT` overwrites. Empty names,
absolute paths, null bytes, and `..` traversal are rejected with `400`. File
content is capped by `DBBASIC_MAX_OBJECT_FILE_BYTES` and the request body is
still capped by `DBBASIC_MAX_REQUEST_BYTES`.

## Admin Ops Events

The operational event feed records object execution failures and auth
activity in one admin-gated stream:

```http
GET /admin/ops
GET /admin/ops?limit=100
GET /admin/ops?kind=execution_error
GET /admin/ops?kind=auth&event=login_failed
GET /admin/ops?identifier=alice@example.com
Authorization: Token <token>
```

Events are newest-first. `execution_error` entries carry `object_id`,
`method`, `error_type`, a truncated `message`, the caller's `user_id`, and
the `correlation_id` linking back to source versions and object logs. `auth`
entries carry `event` (`login_succeeded`, `login_failed`, `logout`,
`session_minted`), the attempted `identifier` on failures, `user_id` on
successes, `auth_method`, and session `label`. Rows never contain passwords,
tokens, or hashes. The feed lives in `data/ops/events.jsonl`, capped to the
most recent 5000 rows. Failed-login rows are queryable per identifier, which
is the data the future login-lockout gate will read.

A third kind, `row_filter_shadow` (`GET /admin/ops?kind=row_filter_shadow`),
appears only while `DBBASIC_ROW_FILTER_INDEX=shadow`: one row when the
permission row filter's index would have returned different rows than the
full scan that was served. It carries `collection`, `user_id`, the `plan`
reason, `full_scan_count`, `index_count`, and up to five record ids under
`missing_from_index` / `only_in_index` -- never record contents. Its writer
throttles itself (one row per collection per minute, 200 per process) so it
cannot push failed-login rows out of the cap. See
[permissions-model.md](permissions-model.md#row-filter-index).

A fourth kind, `permission_readiness` (`GET /admin/ops?kind=permission_readiness`),
is written when permission enforcement or audit is on and the set of
permission problems changes after startup (the last session expired, the
identity store became unreadable, the policy file broke, or one of those
cleared). The server re-checks at most once a minute per process; each row
carries `mode`, the current `problems`, and what `appeared` or `cleared`.
Problems never switch enforcement off; the row is the record of when the box
started answering `401`/`403`/`503` for a reason other than the policy.

A fifth kind, `replication` (`GET /admin/ops?kind=replication`), is written by
the replication journal: `journal_corrupt`, `journal_index_rebuilt`, a
divergence, and `journal_pruned` each time the daemon deletes old segments
(`segments_deleted`, `oldest_seq`, `head_seq`, `bytes_before`, `bytes_after`,
and `checkpointed` when a collection was given a `settled` marker first). A
prune pass that deletes nothing writes no row.

While replication is on and `DBBASIC_REPLICATION_COLLECTIONS` names a
collection that does not exist (no schema, no records, no object), the answer
also carries `"replication": {"warnings": [...]}`, one sentence per name with
a did-you-mean. It is worked out on each request and is absent once the
collection exists. See
[durability-and-recovery.md](durability-and-recovery.md#the-replication-journal-off-by-default).

## MCP Endpoint

AI agents can operate the server through MCP (Model Context Protocol) instead
of raw HTTP. The endpoint speaks JSON-RPC 2.0 over HTTP POST (the Streamable
HTTP transport):

```http
POST /api/mcp
Authorization: Token <admin-token-or-admin-role-session-token>
Content-Type: application/json
```

Supported methods: `initialize` (protocol negotiation, returns an
`mcp-session-id` header), `tools/list`, `tools/call`, and
`notifications/*` (acknowledged with `202`). The gate is the same admin gate
as the rest of the admin surface: the deployment token always works, and an
admin-role session token works when `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`.

Register with Claude Code:

```bash
claude mcp add dbbasic --transport http \
    --url https://your-host/api/mcp \
    --header "Authorization: Bearer YOUR_SESSION_TOKEN"
```

The tool catalog wraps the existing admin surface — objects
(list/read/create/update-source/execute, state, logs, metadata, changes),
collections and records (list/get/create/update/delete), schemas
(get/update/rollback), cross-collection search (`global_search`), the
unified change history, and admin status. Every
tool call is dispatched back through the server's own routing with the
caller's credentials, so tools inherit the same gates, capability flags
(source writes, package installs), permission checks, audit trail, and
correlation ids as external HTTP callers. Tool results carry the underlying
`http_status` plus the route's JSON response, and failures set `isError`.

Give each agent its own identity instead of the deployment token: create a
user (for example `agent-claude`) with the admin role, mint a labeled session,
and connect with that bearer token, so `/admin/changes` distinguishes agent
actions from operator actions.

## Service Keys (Per-User AI Provider Keys)

Users store API keys for AI providers so the server can call providers on
their behalf. The contract is write-only: set a key, list which services
have one, delete one — key material never appears in any response, never
lives in record collections, and stays out of portable backups (it sits
beside `credentials.tsv` in the owner-only identity directory).

```http
GET    /identity/users/{user_id}/service-keys            -> {"services": [{"service", "created_at", "updated_at"}]}
PUT    /identity/users/{user_id}/service-keys            {"service": "anthropic", "key": "sk-..."}
DELETE /identity/users/{user_id}/service-keys/{service}
```

A signed-in user manages their own keys (session token or cookie; cookie
writes require a same-origin request); the admin gate covers operator
use. Set/remove events land in the ops feed without key material.

## AI Chat (The Shell's Brain)

One conversation turn against an AI provider, using the caller's stored
service key, with optional MCP tool calling:

```http
POST /api/ai/chat
Authorization: Bearer <session-token>   (or the session cookie)

{"message": "find my notes about the flywheel",
 "model": "anthropic:claude-haiku-5-5",
 "tools": ["global_search", "get_record"],
 "max_rounds": 6}
```

Models are named `service:model`; the service picks which stored key is
used (`anthropic`, `openai`). `tools` names a subset of the MCP tool
catalog — handing small models only a few tools keeps their context
small, and the subset is per-request configuration. When the model calls
a tool, the server dispatches it through its own routing **with the
caller's credentials**, so the AI can do exactly what the caller could do
directly — permission checks, row filters, and the audit trail all apply.

Optional fields: `system` (stable instructions, prompt-cached on
Anthropic), `context` (per-request system text such as the local time,
sent after the cached part so it never breaks the cache), `history`,
`attachments`, `session_id`, `source`, `max_tokens` (positive integer,
capped at 8192, 16384 when streaming, or `DBBASIC_AI_MAX_TOKENS_CAP`),
`effort` (`low`|`medium`|`high`|`xhigh`|`max`, sent only to Claude 4.6+
models). Defaults depend on the tool subset: one that includes
`create_object` or `update_object_source` is builder mode (8192 tokens,
effort `high` via `DBBASIC_AI_BUILDER_EFFORT`); anything else is
conversation mode (4096 tokens, effort `low` via `DBBASIC_AI_EFFORT`).

Response: `{"reply", "model", "rounds", "tool_calls": [{name, arguments,
http_status}], "usage": {input_tokens, output_tokens,
cache_read_input_tokens, cache_creation_input_tokens,
largest_prompt_tokens, cost_cents}, "stop_reason"}`, plus `"truncated":
true` when the round limit stopped a tool loop, `"refusal": {category,
explanation}` when `stop_reason` is `refusal` (the `reply` then says the
model declined), and `"cut_off": true` when it is `max_tokens` (the
`reply` is the partial answer plus a note; no tool from that response
runs). A `pause_turn` stop is resumed by the server within the round
limit. See `docs/shell-and-ai.md` "When a Turn Stops Early".

**Streaming.** With `"stream": true` the same endpoint answers
`text/event-stream` (server-sent events) instead of one JSON body:

```text
event: text
data: {"text": "Here are "}

event: tool_call
data: {"name": "global_search", "arguments": {...}, "http_status": 200}

event: done
data: {"status": "ok", "reply": "...", "model": "...", "usage": {...}, ...}
```

`text` events carry the model's words as it writes them (every round's,
including words written before a tool call); `tool_call` events come after
each tool runs; the last event is exactly one `done` (the same object the
JSON response would be, sent after the turn is recorded) or `error`
(`{"status": "error", "error", "http_status"}`, the status the JSON
endpoint would have used). `done.reply` is the authoritative answer: a
turn that ends in a refusal may already have streamed words. Refusals that
happen before the provider is called (flag, session, body, model, tools,
attachments, missing key) are still plain JSON errors with their status
codes. A missing or `false` `stream` is the unchanged JSON endpoint.

Requires `DBBASIC_ENABLE_AI_CHAT=true` and a signed-in session; callers
without a stored key for the model's service get a pointed 400. Timeout
per provider round: `DBBASIC_AI_TIMEOUT_SECONDS` (default 60); default
model: `DBBASIC_AI_DEFAULT_MODEL`.

## Text-to-Speech

```http
POST /api/tts
Authorization: Bearer <session-token>   (or the session cookie)

{"text": "one note matches", "voice": "en-us", "engine": "local"}
```

Response: audio bytes (`audio/wav` for `engine: "local"`, `audio/mpeg` for
`engine: "openai"`) on success, or `{"status": "error", "error"}` on
failure. `engine` is optional (`"local"` default, or `"openai"` — uses the
caller's stored `openai` service key, no engine ever silently falls back
to the other). Requires `DBBASIC_ENABLE_TTS=true` and a signed-in session.
`text` capped at 800 characters (413 beyond). `DBBASIC_TTS_CLOUD_TIMEOUT_SECONDS`
bounds the cloud path (default 30). See `docs/shell-and-ai.md`'s "Voice"
section for engine details and caching.

## Speech-to-Text

```http
POST /api/stt
Authorization: Bearer <session-token>   (or the session cookie)
Content-Type: audio/webm

<raw audio bytes>
```

Response: `{"status": "ok", "text": "..."}` or the usual error shape. Body
is raw audio bytes (not JSON) in whatever format `Content-Type` says.
Cloud-only — no local engine — calls OpenAI's transcription API with the
caller's stored `openai` service key. Requires `DBBASIC_ENABLE_STT=true`
(off by default even when TTS is on: this costs money per utterance, not
per occasional reply) and a signed-in session. Capped at 10MB per clip
(413 beyond). `DBBASIC_STT_TIMEOUT_SECONDS` bounds the call (default 30).

## Reader

```http
POST /api/read
Authorization: Bearer <session-token>   (or the session cookie)

{"url": "https://example.com/article"}
```

Response: `{"status": "ok", "title", "text", "links": [{n, label, href}],
"final_url", "truncated"}` or the usual error shape. Fetches server-side,
strips HTML to readable text, numbers links in document order. SSRF-hardened
(every hostname, including redirect hops, resolved and checked before the
socket opens; `http`/`https` only; fails closed on any resolution
ambiguity) — see `object_reader.py`. Requires `DBBASIC_ENABLE_READER=true`
and a signed-in session. Also offered as the `read_page` MCP tool for
`/api/ai/chat` — see `docs/shell-and-ai.md`'s "Reading the Web" section.

## Files as a Folder (WebDAV)

Your own files (the `files` collection, the same ones `/api/files` serves)
as a folder any desktop can mount: Linux (davfs2, or the file manager's
"Connect to Server"), macOS Finder, Windows.

```text
/dav/              the root: holds one folder, files/
/dav/files/        your files, one entry per file record
/dav/files/{name}  one file
```

Sign in with **any user name and one of your API keys** (`dbk_...`, from
`/identity/users/{user_id}/api-keys`) as the password, over HTTP Basic;
`Authorization: Bearer dbk_...` works too. Account passwords and session
tokens are refused (a password here would be a login without the login's
rate limits), and cookies are ignored, so a browser session cannot write
here from another site.

| Method | Does |
|---|---|
| `OPTIONS` | `DAV: 1`, no sign-in needed |
| `PROPFIND` | lists (Depth 0, 1 or infinity; the tree is two levels) |
| `GET`, `HEAD` | a file (single byte ranges, ETag, `If-None-Match`); a folder URL gives an HTML index |
| `PUT` | creates a file, or replaces the bytes of the one with that name (same record) |
| `DELETE` | removes the record and its bytes |
| `MOVE` | renames (`Overwrite: F` refuses to replace; a case-only rename is a rename) |
| `COPY` | a new file with the same bytes |
| `PROPPATCH` | 207 with 403 for every property: none are writable |
| `MKCOL`, `LOCK`, `UNLOCK` | 405: there are no folders and no locks |

Writes pass the same gates as `/api/files` and the collection routes
(quota, permission policy, before-write hooks). `If-Match` and
`If-None-Match: *` make a PUT, DELETE or MOVE conditional (412 when they do
not hold). Only the caller's own files are listed, even ones others can read.
Duplicate filenames show as `name (2).ext`, oldest first; the records are
not renamed. Files are served with `Content-Security-Policy: sandbox`, and
as attachments unless they are a safe inline type.

Without locks the server is WebDAV class 1: davfs2 needs `use_locks 0`, and
Finder mounts it read-only.

Requires `DBBASIC_ENABLE_WEBDAV=true` and `DBBASIC_ENABLE_USER_FILES=true`.
A PUT may be larger than `DBBASIC_MAX_REQUEST_BYTES`, up to
`DBBASIC_WEBDAV_MAX_FILE_BYTES` (default 50MB, read into memory whole),
and the user files quota still applies (507 when a replacement would
exceed it, 413 for a new file).

## Mail Sync (IMAP, Inbound)

New mail in a person's own IMAP mailboxes, copied into their inbox
(app-messaging's `message_threads`, `messages`, `message_recipients`).
Package `app-mail-sync`; pure logic in `object_mail.py`, the I/O in the
scheduled object `system_mail_sync`.

Turning it on:

1. The operator sets `DBBASIC_ENABLE_MAIL_SYNC=true`. Off otherwise; the
   pass then does nothing and its report names the variable. A
   `feature_flags` row `mail_sync_enabled` = `off` stops it again without a
   redeploy.
2. Install `app-messaging`, then `app-mail-sync` (it declares its schedule,
   every two minutes, and its home-page count).
3. The person opens `/mail/accounts`, adds the account (server, port, `ssl`
   or `starttls`, user name, optional folders) and saves its password
   there. The password goes to their identity vault as the service
   `imap-<account id>` (`PUT /identity/users/{user_id}/service-keys`); it is
   never a record field, and the page only shows whether it is set.

What it does and does not do:

- Folders are opened read-only (EXAMINE) and messages fetched with
  `BODY.PEEK[]`, so nothing is marked read on the server. `is_read` is the
  server's `\Seen` flag when the message was copied. Messages are chosen by
  UID, so mail already read in another program is still copied.
- The first sync of a folder takes the newest 200 messages of the last 30
  days. Each pass then copies at most 50 messages and 25 MB per account;
  a message over 10 MB is copied as headers with a line saying so. Every
  connection has a 30 second timeout.
- Blank folders means INBOX plus the Sent folder (found by its `\Sent`
  attribute), written back to the account. Mail in Sent, or from the
  account's own address, is `outbound`.
- Replies are threaded by `In-Reply-To` and `References`, only among the
  same person's messages, never by subject. The same message in two
  people's mailboxes is two rows.
- Folder, UID, `References` and the list headers (`List-Unsubscribe`,
  `List-Unsubscribe-Post`, `List-Id`, `Precedence`) are kept in
  `mail_synced_messages`. They are stored, not acted on: the server opens no
  URL from a message and sends no mail.
- A failure (refused login, unreachable server, missing folder) is written
  on the account as `sync_attempts` and `sync_error`; the account then waits
  longer between tries (2 minutes doubling to 30), and after three failures
  in a row it is counted on the home page. Setting `sync_attempts` to 0, or
  saving the password again, tries at once.
- The server connects only to public addresses unless
  `DBBASIC_MAIL_SYNC_ALLOW_PRIVATE_HOSTS=true`, so a member cannot use an
  account to probe the server's own network. `security: plain` (no TLS) is
  allowed only to this machine itself.

How big it gets: one `messages` row, its recipient rows and one
`mail_synced_messages` row per message that arrives after the first
window, and nothing twice (every id is derived from the owner, the account
and the Message-ID). Nothing is trimmed, so the inbox grows as the mailbox
does, and so does the change log for those collections unless
`DBBASIC_CHANGE_LOG_RETENTION_DAYS` is set. An account with nothing new
writes nothing; its `last_synced_at` is refreshed at most hourly.

Not built: sending, AI triage, unsubscribing, attachments (named at the end
of the body, not copied), and following flag changes after a message was
copied.

## Backups

Runtime backups are tar/gzip archives of the object source and the
runtime data directory. Exactly what is in one:

- **Included:** object source; every collection's records and schema;
  record/source/schema/package/file change logs and versions; object
  `files/`; **`user_files/`** (the bytes behind every `files` record);
  **`permissions/`** (the policy); and, from `identity/`, **`users.tsv` and
  `accounts.tsv`** (who the users and accounts are, their status and roles).
- **Deliberately not included:** `identity/credentials.tsv` (password
  hashes), `identity/sessions.tsv` and `identity/api_keys.tsv` (token
  hashes) and `identity/service_keys.tsv` (third-party provider secrets),
  plus deployment secrets, caches, rate-limit state and dot-files. A backup
  is downloadable and sits beside the data it protects, so it must not be a
  second copy of every secret. The cost: a box restored from a backup
  knows its users and roles but nobody can sign in until credentials are
  re-issued (password reset, new API keys, service keys re-entered).
- **Verify tells you if it is complete.** `object_backup.py verify` (and
  `verify_runtime_backup`) lists `missing_file_bytes`: `files` records
  whose bytes are not in the archive (a backup taken before `user_files/`
  was included, or with the bytes already lost). The archive is still `ok`
  (restorable) but the CLI exits 2 and each one is a warning.

The archive holds personal data and business records, so
the surface is **strictly admin-gated** (admin token or admin-role
session; never public):

```http
GET    /admin/backups                 -> {backups: [{id, created_at, size, kind, scope}], count, schedule}
POST   /admin/backups                 -> {backup: {id, created_at, size, kind, scope}}   (creates one now, 201)
GET    /admin/backups/{id}/download   -> the archive bytes (application/gzip, attachment)
```

`kind` is `manual` (created on demand), `package` (auto restore point
before a package install; `scope` is the package), or `restore-point`.
The `/admin/status` `capabilities.backups` block reports
`{available, can_create, can_download, can_restore, scheduled, schedule}`
so clients gate their buttons off real capability. Restore over HTTP is
not exposed yet (`can_restore: false`); use the `object_backup.py restore`
CLI, which is deliberately a deliberate, on-box operation.

**Scheduled backups that leave the box are a config option, off by
default.** Set `DBBASIC_BACKUP_DESTINATION` and the daemon writes a
snapshot there on an interval and restore-tests every one; see
[scheduled-backups.md](scheduled-backups.md). The snapshot holds exactly
what the archive above holds. The admin surface:

```http
GET    /admin/backups/scheduled        -> {scheduled_backups: {enabled, healthy, problems, last_good_backup, last_restore_test, ...}}
POST   /admin/backups/scheduled/run    -> 202 {started: "backup", scheduled_backups}   (back up now, then restore-test it)
POST   /admin/backups/scheduled/test   -> 202 {started: "restore_test", scheduled_backups}   (restore-test the newest snapshot now)
```

Both POSTs start the work on a thread and answer at once; the outcome is
read back from the status (here, `/admin/status` `scheduled_backups`, and
`alerts`). 409 when backups are off, there is nothing to test, or a run is
already going. `capabilities.backups.destination_configured` says whether
a destination is set. `DBBASIC_BACKUP_SCHEDULE` (an external timer calling
`object_backup.py create`) still works and is still only recorded for
display. On-demand create and download always work regardless.

## Realtime Push (Websocket)

Clients get live record-change signals over a websocket at `/ws`, so open
pages auto-update the instant something changes — no polling. The durable
event log (see the runtime contract) remains as the poll-based fallback.

```
WebSocket  wss://your-host/ws
```

Connect with your session (the `dbbasic_session` cookie is sent
automatically; a bearer/admin token also works). Anonymous connections
are closed. Then speak a tiny JSON protocol:

```json
// client -> server
{"action": "subscribe",   "collections": ["notifications", "notes"]}
{"action": "unsubscribe", "collections": ["notes"]}
{"action": "ping"}

// server -> client
{"type": "welcome",    "user": "dan"}
{"type": "subscribed", "collections": ["notifications", "notes"]}
{"type": "record", "collection": "notes", "record_id": "…", "action": "create"}   // or "update" / "delete"
{"type": "pong"}
```

The `record` message is a **signal, not data** — only the collection,
record id, and action travel, never the record body. The client refetches
through the normal permission-enforced API. Two guarantees follow the same
rules as reads: you can only `subscribe` to a collection you may read, and
with enforcement on you only receive events for records your row filters
would let you see (a private note's change is never signalled to another
user). The signal does not depend on which field changed: a change to only a
field you cannot read still signals the row, as the row's `rev` would tell you
on your next read. Requires `DBBASIC_ENABLE_REALTIME` (default on); the reverse proxy
must forward websocket upgrades (Caddy does by default). Single-process
deployment assumption applies — see
[asgi-realtime-direction](asgi-realtime-direction.md).

The shared nav (`/nav`) and every app page already use this. The
notification bell subscribes to `notifications` and updates live (with a
20s poll as backup); each list page (`/notes`, `/tasks`, `/contacts`, …)
subscribes to its own collection and re-renders when a record it can see
changes — in another tab, by another user, or by an agent — over the same
single shared socket. Any page opts in with one line:
`window.dbbasicSubscribe(collection, handler)`.

## Global Search

Records can be searched across every collection whose schema declares
searchable fields (see the schema field contract's `search` section):

```http
GET /api/search?q=flywheel+growth&limit=10
GET /api/search?q=flywheel&collections=notes,tasks
Authorization: Token <token-or-session>   (or the dbbasic_session cookie)
```

The query is split on whitespace; every term must match at least one
searchable field (case-insensitive substring), and a short hex-ish query
also matches record ids by prefix. Results come back per collection with
no ranking:

```json
{
  "status": "ok",
  "query": "flywheel growth",
  "limit": 10,
  "results": {
    "notes": [{"id": "n1", "content": "flywheel growth loop"}],
    "tasks": []
  },
  "total_count": 1
}
```

Each result record is trimmed to the schema's `search.result_fields`
(default: `id` plus the schema's `views.list_fields`, falling back to the
searchable fields). Search runs inside the permission engine: with
enforcement on, collections the caller cannot read are skipped entirely,
row filters hide other users' records, and field permissions redact
fields before results are returned — the same subject resolution as
record reads (admin token, session token, or session cookie). Without
permission checks the endpoint stays behind the admin gate. Malformed
`search` sections surface in a `warnings` list instead of failing the
whole request.

## Admin Collection And Schema Inspection

`/collections` and `/schemas` remain the data and schema API surfaces. Scroll
and operator dashboards should use the admin inspection aliases for read-only
collection, record, changelog, schema, and schema-version views. This lets a
public staging reverse proxy expose inspection routes without exposing the broad
write-capable collection and schema routes.

```http
GET /admin/collections
GET /admin/collections/{collection}
GET /admin/collections/{collection}/records
GET /admin/collections/{collection}/records/{record_id}
GET /admin/collections/{collection}/changes
GET /admin/collections/{collection}/records/{record_id}/changes
GET /admin/schemas
GET /admin/schemas/{collection}
GET /admin/schemas/{collection}?versions=true&limit=10
GET /admin/schemas/{collection}?version=1
Authorization: Token <token>
```

The responses match the underlying read-only `GET /collections*` and
`GET /schemas*` responses.

## Admin Collection Record Writes

Operator screens can create, update, and delete collection records through
narrow admin aliases without exposing the broad write-capable
`/collections/*` routes through the reverse proxy:

```http
POST /admin/collections/{collection}/records
PUT /admin/collections/{collection}/records/{record_id}
DELETE /admin/collections/{collection}/records/{record_id}
Authorization: Token <token>
```

These aliases route to the same handlers as `POST /collections/{collection}/records`,
`PUT /collections/{collection}/records/{record_id}`, and
`DELETE /collections/{collection}/records/{record_id}`, so request bodies,
responses, schema validation, field permissions, record change history, and
permission enforcement behave identically. Writes require the admin token (or
enforced permission policy when enforcement is enabled).

Other write methods on `/admin/collections*` paths — including collection
create or delete — remain unsupported and return `405`.

## Admin Storage And Compaction

Compaction observability and control for append-mode collections (see
[storage-modes.md](storage-modes.md)):

```http
GET  /admin/storage
POST /admin/collections/{collection}/compact
Authorization: Token <token>
```

`GET /admin/storage` returns stats for every collection whose schema
currently declares `"storage": "append"`:

```json
{
  "status": "ok",
  "append_collections": [
    {
      "collection": "events_log",
      "storage": "append",
      "physical_rows": 41200,
      "live_rows": 9800,
      "dead_rows": 31400,
      "bloat_ratio": 3.204,
      "file_bytes": 5872000,
      "sidecar_present": true,
      "compaction_flagged": false
    }
  ]
}
```

This route is deliberately cheap: it never folds a collection's
`records.tsv` to answer, preferring a warm in-process cache entry or the
id→offset sidecar's own row count. A collection neither can answer comes
back as an **estimated** entry instead of paying an O(file) parse on a
status call — `file_bytes` is still real, but `physical_rows`,
`live_rows`, `dead_rows`, and `bloat_ratio` are `null` and
`"estimated": true` is set. `bloat_ratio` is `dead_rows / max(live_rows,
1)`, rounded to 3 decimal places. A classic-mode collection is never
included.

`POST /admin/collections/{collection}/compact` runs
`object_records.compact_collection` under the same gate that protects
other mutating admin record routes (admin token, or enforced permission
policy when enforcement is enabled — there is no single record for this
operation, so the collection-level write check is the whole check):

```json
{
  "status": "ok",
  "collection": "events_log",
  "rows_before": 41200,
  "rows_after": 9800,
  "bytes_before": 5872000,
  "bytes_after": 1398600,
  "duration_ms": 812.4
}
```

Returns `400` for a collection not currently in append storage mode
(nothing to compact) and `404` for an unknown collection. Compaction also
runs automatically — on a write, once a collection's dead-row ratio and
size cross their thresholds, and on a timer if the optional daemon
(`object_daemon.py`) is running — see storage-modes.md for the envs
(`DBBASIC_APPEND_COMPACT_MIN_ROWS`, `DBBASIC_COMPACTION_INTERVAL_SECONDS`,
`DBBASIC_COMPACTION_BLOAT_RATIO`). The `/admin/status` `capabilities.storage`
block reports `{"append_collections": <count>}`.

## Admin Schema Writes

Operator screens can replace and roll back collection schemas through narrow
admin aliases without exposing the broad write-capable `/schemas/*` routes
through the reverse proxy:

```http
PUT /admin/schemas/{collection}
POST /admin/schemas/{collection}
Authorization: Token <token>
```

These aliases route to the same handlers as `PUT /schemas/{collection}` and
`POST /schemas/{collection}`, so request bodies, responses, schema
normalization, and schema version history behave identically. `PUT` replaces
the schema and records a new schema version. `POST` supports action-style
operations; the only supported action is `{"action": "rollback",
"version_id": <id>}`. Both writes require the admin token.

Other write methods on `/admin/schemas*` paths — including schema delete —
remain unsupported and return `405`. The admin aliases still do not install
packages or expose broad `/objects` execution routes.

## Admin Identity Inspection

`/identity/accounts`, `/identity/users`, and `/identity/sessions` remain the
identity management API surfaces. Scroll and operator dashboards should use the
admin inspection aliases for read-only account, user, and session views. This
lets public staging expose identity posture without exposing identity creation,
arbitrary session minting, or session revocation.

```http
GET /admin/identity/accounts
GET /admin/identity/accounts/{account_id}
GET /admin/identity/users
GET /admin/identity/users?account_id=acme
GET /admin/identity/users/{user_id}
GET /admin/identity/sessions
GET /admin/identity/sessions/{session_id}
Authorization: Token <token>
```

The responses match the underlying read-only `GET /identity/accounts*`,
`GET /identity/users*`, and `GET /identity/sessions*` responses. These admin
aliases are admin-token gated and read-only, with one write exception: the
password set/reset aliases (`POST/DELETE /admin/identity/users/{user_id}/password`,
documented under User Passwords). They still do not create accounts or users,
mint sessions, or revoke sessions.

## Device Tokens

```http
POST /admin/device-tokens
GET /admin/device-tokens
DELETE /admin/device-tokens/{name}
```

Issue (the raw `ddt_` token is returned once, 201), list and revoke per-name
device tokens. The admin gate manages every name; a signed-in user only the
names they own; a device token never. A request carrying a `ddt_` token
(Bearer, or the password of HTTP Basic) that is unknown, revoked or malformed
is answered 401 `device_token_invalid` before any route runs, and 429
`device_token_rate_limited` while its address is over the failure limit. See
[device-tokens.md](device-tokens.md).

## Replication

Off unless `DBBASIC_ENABLE_REPLICATION=true`. With it off none of the routes in
this section exists (404) and nothing is written for it. With it on, the box
keeps a journal of every change to the collections named in
`DBBASIC_REPLICATION_COLLECTIONS`
([durability-and-recovery.md](durability-and-recovery.md#the-replication-journal-off-by-default)),
and a second box (a *follower*) can copy those collections by pulling the
journal over HTTPS. This section is everything a follower needs: it can be
written from this page alone.

```http
GET /replication/changes?after=<seq>&epoch=<n>&chain=<hash>&limit=<n>
GET /replication/snapshot?collection=<name>
GET /replication/digest?collections=<a>,<b>
GET /replication/status
POST /admin/replication/keys
GET /admin/replication/keys
DELETE /admin/replication/keys/{key_id}
POST /admin/replication/promote
POST /admin/replication/fence
POST /admin/replication/rejoin
```

Built: the primary's side (the routes a follower reads, and the keys), the
follower's pull ([Running a follower](#running-a-follower)), and promoting a
follower, fencing the old primary and rejoining it
([Promotion and fencing](#promotion-and-fencing)). Promotion is always a
person's act; nothing promotes a box by itself.

This section is the reference. **The operator's guide**, with the setup steps,
the promotion runbook, what each command prints and what to do with a
set-aside, is [replication.md](replication.md); it is not repeated here. Also
routed with replication on (admin only): `GET /admin/replication` (see
[Running a follower](#running-a-follower)).

### Replication keys

A follower authenticates with a replication key, `Authorization: Bearer
drk_<32 characters>`. A key:

- **reads only, and only on the four `/replication/` routes.** Presented to
  any other route (records, objects, admin, `/identity`, `/health`, the
  websocket) it is answered 401 `replication_key_invalid` before the route
  runs, whether or not the key is good. It is never treated as a session, is
  never sent to an identity source, and is nobody: it carries no user and no
  role. This holds with replication off too, and for a key that arrives
  wrapped in something (quotes, brackets, inside HTTP Basic, glued to other
  text): a header that contains a key is refused, never passed on.
- **is scoped.** It names the collections it may read, and `@device_tokens`
  if it may read the device-token stream (hashes and revocations, never a
  raw token). There is no wildcard. What a key can actually read is what it
  names *and* what the box replicates.
- **is stored as a hash.** The key is shown once, when issued. The box keeps
  only its SHA-256, in `identity/replication_keys.tsv` (owner-only, left out
  of portable backups like the rest of `identity/`).
- **is revocable.** A revoked key is 401 on its next request and stays in the
  list as a tombstone.

Keys are managed behind the admin gate, like every `/admin` route.

```http
POST /admin/replication/keys
```

```json
{"name": "second-box", "collections": ["orders", "customers", "@device_tokens"]}
```

`name` is a label for you (1 to 64 printable characters). `collections` is a
non-empty list of collection names and, optionally, `@device_tokens`; at most
64. Any other field is refused. Answer, `201`:

```json
{
  "status": "ok",
  "key_id": "rk_5f0c2a9d1b7e4c33",
  "name": "second-box",
  "collections": ["@device_tokens", "customers", "orders"],
  "created_at": "2026-12-05T10:00:00Z",
  "last_used_at": null,
  "revoked_at": null,
  "key": "drk_abcdefghijklmnopqrstuvwxyz234567"
}
```

`key` is never shown again. When a named collection is not in
`DBBASIC_REPLICATION_COLLECTIONS` the answer also carries
`"not_replicated": ["..."]`: the key is issued, and reads nothing of those
until the setting names them.

`GET /admin/replication/keys` answers `{"status": "ok", "keys": [...],
"count": n}`: every key, revoked ones included, with the fields above except
`key`. `last_used_at` is updated at most once an hour.

`DELETE /admin/replication/keys/{key_id}` answers `{"status": "ok", "key":
{...}}` with `revoked_at` set. Revoking twice is the same answer.

| Status | When |
|---|---|
| 400 | the body is not a JSON object, has an unknown field, or `name` / `collections` is not usable |
| 401 | not the admin gate (a replication key included) |
| 404 | `DELETE` for a `key_id` that does not exist; any of these routes with replication off |
| 405 | another method |
| 409 | the box already holds 100 active keys (1,000 including revoked ones) |
| 503 | the key file cannot be read, or holds a row or header this server did not write (nobody is answered from a damaged file) |

If the key file is found readable by the group or by everyone, the server sets
it back to owner-only on the next read (and takes group and world write off
its directory) and writes a `replication_keys_mode_repaired` ops-log row. It
does not refuse: a stray `chmod` must not lock every follower out.

Issuing and revoking write `replication_key_issued` and
`replication_key_revoked` rows to the ops log (`GET /admin/ops?kind=auth`).

### Who may call the `/replication/` routes

| Caller | `changes`, `snapshot` | `digest`, `status` |
|---|---|---|
| a live replication key | yes, within its scope | yes, within its scope |
| the admin token (`DBBASIC_ADMIN_TOKEN` itself) | 403 `replication_key_required` | yes, every replicated collection |
| anything else (no credential, a session, an API key, a device token) | 401 | 401 |

A key that is unknown, revoked or malformed gets the same answer in every
case, before anything else runs:

```http
401 Unauthorized
WWW-Authenticate: Bearer error="invalid_token"
```

```json
{"status": "error", "error": "Replication key not accepted.", "code": "replication_key_invalid"}
```

Failed attempts are counted per client address. After
`DBBASIC_REPLICATION_KEY_FAILURE_LIMIT` failures (default 20) inside
`DBBASIC_REPLICATION_KEY_FAILURE_WINDOW_SECONDS` (default 900) every further
*failing* request from that address is:

```http
429 Too Many Requests
Retry-After: 840
```

```json
{"status": "error", "error": "Too many failed attempts. Try again later.",
 "code": "replication_key_rate_limited", "retry_after": 840}
```

A good key is never held up by this, so a follower behind the same address as
someone guessing keeps working. The limit cannot be switched off. Each failure
is an ops-log row (`replication_key_refused`, then one
`replication_key_rate_limited` a minute while the address is held) carrying
the address, the reason and eight hex characters of a hash of what was sent:
never the key. The ordinary request rate limit ([Rate Limits](#rate-limits))
applies to these routes as to any other.

One key gets one `changes` or `snapshot` request at a time. A second, sent
while the first is still being answered, is:

```http
429 Too Many Requests
Retry-After: 1
```

```json
{"status": "error", "error": "A request with this key is still being answered.",
 "code": "replication_busy", "retry_after": 1}
```

A follower that pulls one page after another never meets it. `digest` and
`status` are not counted, and it is not a failed attempt.

All four routes are `GET` (anything else is 405) and every answer is sent with
`Cache-Control: no-store`. If the journal or a store cannot be read the answer
is `503 {"status": "error", "error": "replication_unavailable"}` with
`Retry-After`; the reason is in the server's log, not in the answer.

### The journal a follower reads

Every change to a replicated collection is one numbered entry:

```json
{"seq": 4812, "epoch": 3, "prev": "<hash of entry 4811>", "at": "2026-12-05T10:00:00Z",
 "stream": "orders", "kind": "record", "body": {"...": "..."}}
```

- `seq` counts up by one with no gap, across every stream.
- `epoch` is the journal's generation. It goes up when history stops being
  continuous (today: a restore from backup replaced data). A position is the
  pair `(epoch, seq)`.
- `stream` is the collection name, `@device_tokens` for the device-token
  store, or `@epoch` for an epoch marker.
- **An entry's hash** is the SHA-256 (lowercase hex) of the entry as JSON with
  keys sorted, no spaces (`","` and `":"` separators), non-ASCII characters
  written as themselves, encoded as UTF-8. `prev` is the hash of the entry
  before it (`""` for entry 1), so the entries form a chain.
- **A row's rev** is the SHA-256 of the row as JSON in that same form, after
  leaving out every field whose value is `""`. No row is rev `""`.

All values in a row are strings.

| `kind` | `body` | What a follower does |
|---|---|---|
| `record` | `action` (`create`, `update`, `delete`), `id`, `before`, `after` (rows, or `null`), `before_rev`, `after_rev`, `fields` (the collection's column order after the write), `change` (the audit-log line the primary wrote, or `null`). May carry `compensates` (the `seq` it undoes) and `part` (`[index, count]` of a multi-row write). | If its row's rev is `before_rev`: store `after` (or delete the row when `after` is `null`). If it is already `after_rev`: nothing. Anything else: stop, the copies have diverged. |
| `prune` | `removed`: a list of `[id, rev]` pairs; `fields` | Delete each listed row whose rev matches. A listed row it does not hold is fine; a different rev is a divergence. |
| `device_token` | `token_hash`, `before`, `row` (token rows, or `null`), `before_rev`, `after_rev`; may carry `compensates`, `part`. A token row is `token_hash`, `name`, `owner_user_id`, `created_at`, `revoked_at`, and `dns_row_id` when set. | As `record`, keyed by `token_hash`. Never un-revoke a row. |
| `epoch` | `epoch`, `started_after_seq`, `reason` | Nothing to apply. |
| `settled` | `through` | Nothing to apply (the primary's own bookkeeping). |

An entry is applied as stored: the primary has already validated it, so a
follower runs no validation, no hook and no reaction of its own. A follower
that meets a `kind` it does not know must stop rather than skip it.

A write that the primary could not finish is followed by a second entry that
undoes it (`compensates`). Applied in order, the two cancel out; a follower
needs no special case.

### Changes

```http
GET /replication/changes?after=4812&epoch=3&chain=<hash of entry 4812>&limit=500
```

"Give me what comes after entry 4812 of epoch 3, whose hash I believe is
`chain`." `after` and `epoch` are required, written in plain digits. `chain`
is 64 lowercase hex characters; leave it out (or empty) only with `after=0`.
`limit` is 1 to 1000, default 500.

```json
{
  "status": "ok",
  "epoch": 3,
  "entries": [
    {"seq": 4813, "epoch": 3, "prev": "...", "at": "...", "stream": "orders", "kind": "record", "body": {}},
    {"skip": [4814, 4820], "hash": "<hash of entry 4820>"},
    {"seq": 4821, "epoch": 3, "prev": "<hash of entry 4820>", "at": "...", "stream": "orders", "kind": "record", "body": {}}
  ],
  "last_seq": 4821,
  "chain": "<hash of entry 4821>",
  "head_seq": 5120,
  "oldest_seq": 4000,
  "has_more": true,
  "schemas": {"orders": "<hash>"}
}
```

Entries come oldest first. Entries the key may not read are replaced by a
stub, and a run of them by one stub: `skip` is the first and last `seq` of the
run and `hash` is the hash of the last one. So the chain can still be checked
(the next entry's `prev` equals the stub's `hash`) and nothing of those
entries is told but how many there were. `last_seq` is the last `seq` this
page covers and `chain` is its hash: send them as `after` and `chain` next
time. `has_more` true means ask again at once. A follower that is caught up
gets `"entries": []`. `schemas` is the `schema_sha256` (see Snapshot) of each
stream the key may read, as this box holds it now (`null` for one whose schema
cannot be read just now), so a follower checks its own on every pull.

| Status | Body | Meaning, and what the follower does |
|---|---|---|
| 400 | `{"status": "error", "error": "..."}` | a parameter is missing or not usable |
| 401 | `replication_key_invalid` (above) | stop pulling; keep the data; a person looks |
| 409 | `{"status": "error", "error": "chain_mismatch", "epoch": 3, "head_seq": 5120}` | entry `after` exists here but its hash is not `chain`: the two histories differ. Record a divergence and stop. Do not reseed without a person. |
| 409 | `{"status": "error", "error": "follower_ahead", "epoch": 3, "head_seq": 5120}` | `after` is past this box's newest entry. Same: record it and stop. |
| 409 | `{"status": "error", "error": "not_primary", "role": "follower", "primary": "https://...", "epoch": 3}` | this box does not serve changes (`role` is `follower` or `fenced`; `primary` is the box that does, or `null` when it does not know) |
| 410 | `{"status": "error", "error": "cursor_gone", "oldest_seq": 4000, "head_seq": 5120, "epoch": 4}` | the position cannot be continued from: `epoch` is not this box's, or the entries after `after` have been pruned (`after` is below `oldest_seq - 1`). Take a fresh snapshot of every collection and carry on from there. |
| 429 | `replication_key_rate_limited` or `replication_busy` (above) | wait `Retry-After` |
| 503 | `replication_unavailable` | try again later |

Asking with a higher `epoch` than the box has is also 410 and changes nothing
on the box: a key cannot stop a primary from taking writes.

### Snapshot

```http
GET /replication/snapshot?collection=orders
```

One collection, or `@device_tokens`, whole:

```json
{
  "status": "ok",
  "collection": "orders",
  "epoch": 3,
  "seq": 5120,
  "chain": "<hash of entry 5120>",
  "fields": ["id", "customer", "total"],
  "schema_sha256": "<hash>",
  "count": 2,
  "records": [{"id": "o1", "customer": "c9", "total": "1200"}, {"id": "o2", "customer": "c4", "total": ""}]
}
```

The rows are exactly the collection after entry `seq` and before entry
`seq + 1`, even while writes are going on: the snapshot is taken holding the
collection's write lock, and a write that had been cut off half way is undone
first. Rows are sorted by `id` and carry every field (`""` when empty). For
`@device_tokens` the rows are token rows as in a `device_token` entry, revoked
ones included, sorted by `token_hash`.

To seed, a follower takes a snapshot of each collection, remembers each one's
`seq` as that collection's floor, and starts pulling changes from the lowest
`(seq, chain)` of them; it ignores an entry for a collection at or below that
collection's floor.

`schema_sha256` fingerprints the collection's schema as this box reads it
(`""` if it has none). Schemas are not replicated: a follower must have the
same packages installed, and one whose own fingerprint differs should stop
rather than store rows under different rules.

| Status | Body `error` | When |
|---|---|---|
| 400 | (a sentence) | `collection` is missing or not a collection name |
| 403 | `out_of_scope` | the key does not name this collection (the same answer whether or not it exists) |
| 404 | `collection_not_replicated` | the key names it, but it is not in `DBBASIC_REPLICATION_COLLECTIONS` |
| 404 | `unknown_collection` | replicated and in scope, but no such collection exists on this box yet |
| 409 | `not_primary` | as for changes |
| 413 | `snapshot_too_large` (with `limit_bytes`, and `count` when the rows were read) | the answer would be over 64 MiB, or the collection's records file already is (then it is refused before a row is read). Seed that collection from a backup instead. An append-mode collection's file also holds superseded rows; compacting it may bring it under. |
| 429 | `replication_busy` | this key's previous `changes` or `snapshot` is still being answered |
| 503 | `replication_unavailable` | includes: the stored rows match neither side of an unfinished write, so no snapshot is given until a person has looked (see the `replication` ops events) |

### Digest

```http
GET /replication/digest?collections=orders,customers
```

A fingerprint of each collection, to compare two boxes without copying rows.
Without `collections` it covers everything the caller may read.

```json
{
  "status": "ok",
  "role": "primary",
  "epoch": 3,
  "collections": {
    "orders": {"seq": 5120, "count": 2, "hash": "<sha256>", "schema_sha256": "<hash>"}
  }
}
```

`hash` is the SHA-256 of one line per row, `<id> TAB <rev> NEWLINE`, rows
sorted by `id`. For `@device_tokens` each line is `<token_hash> TAB <name> TAB
<owner_user_id> TAB <created_at> TAB <revoked_at> NEWLINE`, sorted by
`token_hash`. `seq` is the journal's newest entry at the moment that
collection was read (under its write lock), so a follower compares its own
copy when it has applied every entry up to `seq` and none for that collection
after it. Unlike changes and snapshot, a box that is
not the primary answers too (`role` says which it is).

400 for a name that is not a collection name; 403 `out_of_scope` when any
named collection is outside the key's scope; otherwise 404
`collection_not_replicated` when one is not replicated here.

### Status

```http
GET /replication/status
```

On a primary:

```json
{
  "status": "ok",
  "role": "primary",
  "epoch": 3,
  "epoch_started_after_seq": 0,
  "epoch_chain": "<hash>",
  "epoch_floors": {},
  "head_seq": 5120,
  "oldest_seq": 4000,
  "collections": ["customers", "orders"]
}
```

`collections` lists what the caller may read here, not everything the box
replicates. Entries `oldest_seq` to `head_seq` can still be pulled.
`epoch_chain` is the hash the epoch's first entry chains to (`""` on a box
that was never promoted): an old primary fenced by this box compares it with
its own journal to show its set-aside is exact; `epoch_floors` names the
collections a reseed before the promotion left it holding past that point
([Promotion and fencing](#promotion-and-fencing)). The admin token also gets
`journal_bytes`, the size of the whole journal on disk. On a box whose role is
`follower` the answer is `status`, `role`, `epoch` and `primary` (a URL or
`null`); the follower's own progress is on `GET /admin/replication`
([Running a follower](#running-a-follower)). A `fenced` box adds `fenced_by`
(the new primary's URL and epoch) and `set_aside` (`count`, `first_seq`,
`last_seq`, `exact`).

A key that can read nothing on this box (none of its collections is
replicated here) gets `status`, `role` and `epoch` only, whatever the role.

### Running a follower

A box becomes a follower of another when replication is on and these are set
(setting one up, step by step: [replication.md](replication.md#setting-up-a-follower)):

| Setting | Meaning |
|---|---|
| `DBBASIC_FOLLOWER_OF` | the primary's base URL. It must be `https://` (the key goes with every request) unless `DBBASIC_REPLICATION_ALLOW_HTTP=true`, for a network you trust. No user name, query or fragment. |
| `DBBASIC_FOLLOWER_KEY_FILE` | an absolute path to a file holding the replication key the primary issued, and nothing else. It must be a regular file owned by the user the server runs as and readable by that owner only (`chmod 600`); otherwise the follower does not use it and says so. |
| `DBBASIC_REPLICATION_COLLECTIONS` | what it follows: the same names as on the primary (they must be in the key's scope). |
| `DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA` | optional. `1` lets the first reseed replace rows this box already holds in a followed collection (see below). Unset, such a box is not made a follower. |
| `DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS` | optional, default `900`. How long after its last good pull a follower of `@device_tokens` still lets device tokens authenticate (see below). |

With `DBBASIC_FOLLOWER_OF` unset nothing below happens.

**A box that already holds rows.** The first pull replaces every followed
collection with the primary's copy. So a box is not made a follower while any
collection it would follow (or its device-token store) already has rows, and
its replication state does not say follower yet: the pull ends `misconfigured`
naming those collections, writes one `follower_refused_local_data` row to the
`replication` ops log, and replaces nothing; the server says the same at start.
Move that data away first, or set `DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA=1` to let
it be replaced.

**Read-only.** On a follower every collection it follows (and the device-token
store, when `@device_tokens` is named) takes no write but the primary's. Every
write route answers:

```http
409 Conflict
```

```json
{"status": "error", "error": "This box is a follower for orders; write to the primary at https://primary.example",
 "code": "follower_read_only", "collection": "orders", "primary": "https://primary.example"}
```

That covers record create, update and delete, compaction, retention, a
bulk import, issuing and revoking device tokens, and an object that tries to
write such a collection (a `GET` object runs; its write is the 409). On a
follower, `POST`, `PUT` and `DELETE` to any object, and package restore, are
409 too, whatever they would write. A device token still authenticates (but
see below), and its last use is not recorded. Collections it does not follow take writes as
usual. Installing a package works (schemas are not replicated, so a follower
needs the primary's packages); a seed for a followed collection is skipped
(`"status": "skipped"`), since its rows come from the primary.

**The pull.** One pull seeds every followed collection from a snapshot when it
has no position, then asks for changes until there are no more, storing each
entry as the contract above says and writing its position after every entry. A
pull is `object_replication.pull_once(<data dir>)`. The daemon runs it (see
"The daemon on a follower" below); it can also be stepped by hand or by a
script. One runs at a time on a box, and a second started meanwhile does
nothing. Its state is in
`<data dir>/replication/follower.json` (owner-only; never the key):

| `state` | Meaning | What happens next |
|---|---|---|
| `ok` | caught up at the last pull | the next pull carries on |
| `reseeding` | taking snapshots (also: a followed collection does not exist on the primary yet) | the next pull takes them again, from the start |
| `diverged` | a row here matched neither side of an entry, or the primary answered `chain_mismatch` / `follower_ahead`. Nothing was written; `divergence` says where, and a `replication` ops-log row too | stopped until a person asks for a reseed (`object_replication.request_reseed`; while a pull or digest pass runs it raises `FollowerBusyError`: ask again) |
| `schema_mismatch` | this box's schema for a collection is not the primary's | stopped: install the same packages, then ask for a reseed |
| `unauthorized` | the primary refused the key (401 or 403) | data kept; tried again once a minute |
| `unreachable` | the primary could not be reached, or answered 502 to 504 | tried again after 1, 2, 4 ... seconds, at most 60, less up to a quarter at random |
| `not_primary` | the configured box says it is not the primary | backoff as above |
| `rejected` | the primary's answer did not check out (shape, size, sequence) | nothing written; backoff as above |
| `misconfigured` | the key file cannot be used, this box's `state.json` says it is a primary that has written entries, or the box already held rows (above) | fixed by the operator |
| `local_error` | this box's own disk failed a write, or anything else went wrong that no other state names (`last_error` gives its type) | backoff; the entry is tried again |

A `429` is waited out for its `Retry-After` and is not counted as a failure. A
`410` starts one reseed; a second `410` straight after it is `rejected`. A pull
never raises: whatever happens ends in one of the states above, saved, with its
backoff.

**Schemas, on every pull.** Every changes page names the primary's schema
fingerprint for each stream (`schemas`, see Changes). The follower compares each
followed collection's with its own on every page; a difference on either side (a
package upgraded on one box and not the other) stops the pull as
`schema_mismatch`, recorded like a divergence (`divergence.kind` is `schema`, and
a `replication` ops-log row), before any entry of that page is stored.

**Power loss.** The rows an entry stores reach the disk before the position
that counts them: a rewritten records file is fsynced before its rename, the
rows file, change log and their directory after it, and only then is
`follower.json` written (itself fsynced, then its directory). So after a power
loss the position is never ahead of the rows, nor more than one entry behind.
This costs a few fsyncs per entry.

**Device tokens on a follower.** A token revoked on the primary stops working
on a follower of `@device_tokens` only once a pull has copied the revoke. So
while the copy may be out of date, a device token is answered `503` (as when the
identity store cannot be read: `Retry-After`, try again) rather than trusted:
before the first good pull, while the follower is `diverged` or
`schema_mismatch`, and once its last good pull is more than
`DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS` ago (default 900). This is not counted as
a failed attempt. A follower cannot revoke a token itself; a token the
`dns_names` check would revoke is refused `401` there, and revoked by the
primary.

**What a follower checks before it writes anything.** Each answer is checked
before it is parsed: a changes page is at most 8 MiB and one million JSON tokens
(commas, colons, brackets and braces); a page over either is asked for again one
entry at a time, up to 48 MiB (room for a row's before and after copies of a
16 MiB field). A snapshot is at most 64 MiB (the primary's own limit) and eight
million tokens; an error body is read only for its code, from its first 64 KiB.
Nothing may nest deeper than 16 levels. Then it must be JSON of the documented
shape. Each entry's `seq` follows the last
and its `prev` is the hash of the last (a skip stub moves the chain); its
`epoch` is the page's; the page's `last_seq` and `chain` match its entries. An
entry for a stream it follows must carry rows of strings under field names a
records file can hold, an `id` that is a record id and is the entry's, and an
`after_rev` (and `before_rev`) that is the rev of the row it carries, recomputed
here; a create's `before_rev` is `""`, so a create never replaces a row. A kind
it does not know stops the pull. A request never follows a redirect and never
goes through a proxy (`http_proxy`, `https_proxy` and the like are ignored), so
the key only ever goes to `DBBASIC_FOLLOWER_OF`. Each socket read waits at most
20 seconds and a whole request at most 120, however slowly the bytes come.

**What it does not do.** Storing an entry runs no validation, no default, no
computed field, no transition, no `unique` or `locked_when` check, no locked
check, no hook, no rollup, no event and no handler: the primary already did
all of that, and a rollup's update arrives as its own entry. A device token
revoked on the follower is never made active again by an entry (except one
undoing the primary's own unfinished revoke) or by a reseed. A reseed replaces
the followed collections' rows; it does not copy the change log, which carries
on from the entries applied after it.

**The daemon on a follower.** `python object_daemon.py` on a follower runs
only: its heartbeat, the pull, the digest pass and the rate-limit cleanup. It
skips the scheduler, the queue, events, change dispatch, auto-transitions,
rollups, materializations, notifications, mail, connectors, compaction, the
journal prune, the retention passes, scheduled backups and the attention
providers: those run on the primary, and their results arrive as entries (run
here too, each would happen twice). Its boot banner and `GET /daemon/status`
(`daemon.reactions.follower`) say `follower: reactions off`; there the only
reaction problem reported is `daemon_not_running`. The pull honours the
backoff above and, while the primary says `has_more`, asks again at once.

**The environment and `state.json` must agree.** `replication/state.json`
says what a box is; `DBBASIC_FOLLOWER_OF` says what it should be. The server
and the daemon both refuse to start, naming the conflict, when state.json says
`follower` (or `fenced`, or cannot be read) and `DBBASIC_FOLLOWER_OF` is not
set (as a primary it would take writes and rerun every reaction), and when
`DBBASIC_FOLLOWER_OF` is set on a box whose state.json says `primary` and whose
journal holds entries (a promoted box: unset the variable). A primary that has
written nothing becomes a follower at its first pull. If the two come to
disagree while the daemon runs, it is held: heartbeat and rate-limit cleanup
only, no reaction and no pull, and one log line says why.

The stored role is read whether or not replication is on (a box that never
replicated has no `state.json` and is unaffected). A box whose `state.json`
says `follower` or `fenced`, or cannot be read, does not become a primary
because `DBBASIC_ENABLE_REPLICATION` was switched off: the server and daemon
refuse to start, naming the file, since it would take writes to collections it
only copies, unjournalled, and rerun every reaction.

**Leaving replication.** The one way out, run by a person (not promotion:
nothing is fenced and no other box is told):

```
python -m object_replication leave --base-dir <data dir> --yes
```

Stop the box's server and daemon first. Without `--yes` it only says what it
would do. It is refused while a pull or digest pass holds the box's pull lock,
or while the daemon's heartbeat is less than 60 seconds old (a server is not
detected: it holds no lock between requests). It rewrites `state.json` to a
primary that names no primary, starts a new epoch, and writes one
`left_replication` row to the `replication` ops log. Unset
`DBBASIC_FOLLOWER_OF` before starting the box again.

**The digest pass.** Every `DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS`
(default 300), and when the follower is idle after catching up (a pull stored
entries and a later one found nothing new; at most every 30 seconds), the
daemon asks the primary for its [digest](#digest), pulls forward to its `seq`
(a digest's `seq` is the primary's whole journal head, so any write anywhere
moves it), and compares each followed stream whose copy here is exactly the
one that digest describes: the
primary's `seq` for it is at or below this box's position, and nothing was
stored here for that stream after it. The others are skipped (a copy a step
behind or ahead is not a divergence); a pass that compares nothing is tried
again at the next idle pass. A difference is a divergence even when
no entry will ever touch the row (a hand edit, a bad disk): the state becomes
`diverged` with `divergence.kind` `digest` and both hashes, a `replication`
ops-log row is written, and nothing is overwritten. Only while the state is
`ok`.

**One attention item per divergence.** While the pull is stopped (`diverged`
or `schema_mismatch`) the follower holds one attention item,
`replication_follower` (severity `urgent`, linking to `/admin/replication`),
written once when the divergence is recorded and removed when the pull is `ok`
again. It needs the `app-nav` package's `attention_counts` collection; it is
shown to admins only.

```http
GET /admin/replication
Authorization: Token <admin token>
```

Admin only, and routed only with replication on. On a follower:

```json
{
  "status": "ok",
  "replication": {
    "role": "follower", "epoch": 3, "primary": "https://primary.example",
    "follower": true, "collections": ["customers", "orders"],
    "state": "diverged", "seq": 5120, "primary_head_seq": 5124,
    "lag_entries": 4, "lag_seconds": 40, "seconds_since_last_ok": 12,
    "last_ok_at": "2026-12-05T10:00:00Z", "last_applied_at": "2026-12-05T09:59:58Z",
    "next_attempt_in": null, "failures": 0, "reseeds": 1, "last_error": "diverged at entry 5121",
    "divergence": {"seq": 5121, "stream": "orders", "id": "o-17", "kind": "record",
                   "expected_rev": "<hash>", "local_rev": "<hash>", "at": "2026-12-05T10:00:00Z"},
    "schema_mismatch": null,
    "last_digest_at": "2026-12-05T09:58:00Z",
    "last_digest": {"compared": ["customers", "orders"], "skipped": {}, "diverged": null}
  }
}
```

Lag is as of the last good pull: `lag_entries` is the primary's head then
minus this box's position; `lag_seconds` is `0` when that pull caught up and
the state is `ok`, else the seconds since the last pull that did (`null` if
none has), so it grows while the primary cannot be reached.
`seconds_since_last_ok` says how old that is. `divergence` is set while the
state is `diverged`, `schema_mismatch` (the same shape, `kind` `schema`) while
it is `schema_mismatch`. On a primary the answer is `role`, `epoch`,
`primary` (`null`), `follower` (`false`), `collections`, `head_seq`,
`oldest_seq` and `journal_bytes`. `GET /admin/ops` carries the same object
under `replication` on a follower (beside any `warnings`); on a primary it is
unchanged.

### Promotion and fencing

When the primary is lost, a person promotes a follower. Nothing does it
automatically: two boxes that each decide the other is gone would both take
writes. The rules the server keeps:

- **`replication/state.json` decides the role.** The environment only has to
  agree with it. A box whose environment disagrees (a promoted box still
  configured as a follower, a follower with no `DBBASIC_FOLLOWER_OF`, a box
  rejoined to one primary but configured for another) refuses to start, and
  its daemon holds (no pull, no reaction); the refusal says what to change.
  The environment never overrides the state file.
- **A new epoch continues the numbering.** The promoted box's first entry is
  an epoch marker at its position + 1, chained to the last entry it holds.
  Any follower that asks with the old epoch gets `410` and reseeds.
- **An old primary that comes back is fenced**, by its *peer probe* (below) or
  by a person. A fenced box takes no write to a replicated collection
  (records, objects, imports, package seeds and restore, device tokens: `409`
  naming the new primary), authenticates no device token, and runs no
  reaction. It still starts, read-only, so clients are told where to go.
- **A higher epoch seen in a request never fences by itself.** It only asks
  for a peer probe; the probe fences only on a peer that answers, with a key
  this box holds, that it is the primary of a higher epoch. Two primaries of
  the same epoch are reported, never fenced: an ops event, an attention item
  ("Replication: two primaries") and `split_primary` on `GET
  /admin/replication`, until a probe no longer finds it. Stop one of them,
  then fence it by hand and rejoin it.
- **Nothing is merged or dropped.** The writes the old primary took that the
  new one never received (its *unreplicated tail*: exactly those entries,
  nothing else) are copied byte for byte to
  `replication/set-aside/epoch-<E>-<first>-<last>.jsonl` on the old box. A
  person decides what to re-enter. A device-token revocation in the tail is
  named: that token still works on the new primary until it is revoked there.
- **A write is promoted whole or not at all.** One write can be several
  entries (a token rotation, a multi-row seed or import, a prune in chunks).
  A follower that lost its primary part way through one undoes the part it
  stored when it is promoted (it keeps what it needs for that, including the
  rows a prune removed, in `replication/open-batch.jsonl` while the write is
  open), so the new epoch starts before that write and the old primary sets
  the whole of it aside. A promotion that could not undo it (forced) is never
  reported as exact. Noting costs one append per entry (the note is synced to
  disk once per page), so a large seed copies at the same pace as any other
  write; if the machine itself crashes before that sync, promotion finds the
  note short and refuses (`split_batch`) instead of undoing less than it
  stored.

**Promoting a follower: the operator's steps.** Stop the old primary or cut it
off from clients; read the follower's `epoch` (`GET /admin/replication`);
`python -m object_replication promote --base-dir <data dir> --expected-epoch
<its epoch> --primary-is-stopped` (or `POST /admin/replication/promote` with
`{"expected_epoch": <its epoch>, "primary_is_stopped": true}`); unset
`DBBASIC_FOLLOWER_OF` and `DBBASIC_FOLLOWER_KEY_FILE`; restart the server and
daemon; point clients at it; then `release-reactions --set-aside-checked`
once the queued mail has been compared with the old primary's. The numbered
runbook, with the output of each step, is in
[replication.md](replication.md#promoting-a-follower-the-runbook). What the
server keeps to as it does this:

- It waits up to 30 s for a pull under way to finish, and refuses (`409`, with a
  `code`) a follower that is not a whole copy: one mid-reseed (always), or in a
  state other than `ok`, `unreachable` or `unauthorized` (unless `"force":
  true`). A follower in state `not_primary` is refused as `primary_elsewhere`:
  its primary says it was replaced, so another box was most likely promoted
  already; promoting this one too would make two primaries of one epoch.
- Until the restart without `DBBASIC_FOLLOWER_OF` it takes no write.
- Mail, connectors and timed transitions act on a row's state (`queued` mail
  is sent), and a `sent` mark the old primary wrote may be in its unreplicated
  tail: sent once there, it would be sent again here. So they stay held on a
  promoted box (`row_reactions: "held"` on `GET /admin/replication`, and an
  urgent attention item `replication_row_reactions_held`) until
  `release-reactions --set-aside-checked` (CLI only; there is no route). The
  item goes when the hold does: on release, or when the box is fenced or
  rejoins.
- Before the old primary is started again, give it `DBBASIC_REPLICATION_PEERS`
  naming the new primary (and `DBBASIC_REPLICATION_PEER_KEY_FILE`), or fence it
  by hand first: started with its old environment, nothing asks it to stand
  down and it takes writes as a second primary. It says so at start (a
  `replication WARNING` banner), on `GET /admin/replication`
  (`no_peers_warning`) and with an attention item.

Promotion sets the reaction cursors (change dispatch, notify) past every
change the box copied, and moves scheduled tasks on from now (an overdue
one-time task is paused, not run), so no reaction the old primary ran runs
again: change-log reactions are at most once across a promotion. A change
the old primary wrote but never dispatched before it died is not dispatched
on the new one either. The cursors are timestamps: if the old primary's
clock ran ahead of the new one's, the new box's own changes in that gap are
not dispatched; the promotion says so (`reaction_cursor_ahead_seconds`, an
ops event, its first next step). A crash part way through promotion leaves a
box that takes no writes and runs nothing; run `promote` again to finish it.

After a reseed, a collection's snapshot can hold entries past the
follower's position. The promoted box records those as `epoch_floors`
(`{collection: seq}`, in its `GET /replication/status`), and the old
primary keeps the entries the new one already holds apart from its
set-aside: `held_by_new_primary` counts them and `held_file` names the file
beside the set-aside that holds them (nothing is dropped). A floor above
the old primary's head is not used and makes the set-aside not exact; a
floor for a collection with no entry in its tail leaves nothing out and is
ignored. Entries kept apart count toward `exact` only when the floors are
the new primary's own: read from its status by the probe, or given by hand
and confirmed by its status when the fence asks it (`floors_confirmed` in
`fenced_by`). Floors typed by hand that the new primary cannot confirm
still write the held file, but the set-aside is not exact, so `rejoin`
waits for a person to compare the held file with the new primary. A probe that finds a new primary whose `epoch_floors` are
malformed fences all the same, without floors (not exact), and logs
`peer_floors_malformed`.

The daemon asks before each reaction pass, each message and each
dispatched change whether the box may still react, so a box fenced while a
pass runs stops at the next item; a message already handed to the mail
server when the fence lands is sent, and its `sent` mark is refused.

**Fencing by hand**, when the old primary cannot reach the new one (see
[replication.md](replication.md#fencing) for the values to copy, and for
confirmed and unconfirmed floors):

```
python -m object_replication fence --base-dir <data dir> --epoch <new epoch> \
    --primary <new primary URL> --started-after-seq <its epoch_started_after_seq> \
    --chain <its epoch_chain> --floors '<its epoch_floors, as JSON>'
```

or `POST /admin/replication/fence` with the same fields (`epoch`, `primary`,
`started_after_seq`, `chain`, `floors`), all from the new primary's
`GET /replication/status`. Without `floors` the set-aside is not exact. When
the new primary is one of `DBBASIC_REPLICATION_PEERS` and answers, the
`floors` given must be the ones its status shows, or the fence is refused
(`floors_differ`) before anything changes; when it cannot be asked, entries
the floors keep apart leave the set-aside not exact. The answer's `set_aside` says how many entries
were set aside, their seqs, and whether the copy is `exact`: the old journal
reaches back to the fork and its entry there carries the new epoch's
`epoch_chain`. A copy that is not exact lists its `problems`.

**Rejoining the old primary as a follower** (steps in
[replication.md](replication.md#rejoin)): `python -m object_replication rejoin
--base-dir <data dir> --primary <new primary URL>` (or `POST
/admin/replication/rejoin` with `{"primary": ...}`; `202`), then set
`DBBASIC_FOLLOWER_OF` and `DBBASIC_FOLLOWER_KEY_FILE` (a key the new primary
issued) and restart. It refuses a set-aside that is not exact unless `--force`.
The old journal is moved to `replication/retired/`, never deleted. With a
set-aside that is not exact (some writes may be in no set-aside, such as pruned
entries), it first copies every replicated collection's files and the
device-token store to `replication/retired/data-epoch-<E>-<time>/`, because the
reseed replaces those rows. `leave` refuses a fenced box: it would make it a
primary again beside the one that replaced it. The first pull reseeds every
followed collection; another follower of the old primary is moved the same way
(its next pull is answered `410`), so nothing it took from the old primary
after the fork survives. A box that was rejoined does not pull until its
settings name the primary it was rejoined to.

**The peer probe.** A primary with these settings asks its peers, at start
(before the first request) and from its daemon (before the first reaction,
then every interval), whether one is the primary of a higher epoch:

| Setting | Meaning |
|---|---|
| `DBBASIC_REPLICATION_PEERS` | comma-separated base URLs of the other boxes (`https://`; `http://` only with `DBBASIC_REPLICATION_ALLOW_HTTP=true`) |
| `DBBASIC_REPLICATION_PEER_KEY_FILE` | absolute path of an owner-only file holding a replication key the peers issued (any collection) |
| `DBBASIC_REPLICATION_PROBE_SECONDS` | seconds between the daemon's probes (default 15) |

A peer that cannot be reached is the partition case: the box goes on as
primary (a probe cannot fence what it cannot ask). It is not silent: a
primary with active replication keys whose probe cannot run (key file
unreadable or not owner-only, a peer unreachable, `401`, an answer that is
not a status) gives the same warning as one with no peers (below), naming
the peer and what failed, until a probe works again. So does a probe that
has stopped: no record newer than three probe intervals (or none at all
once the process has run that long), or a record that cannot be read; the
daemon may be down.

**A newer primary that cannot fence this box holds its writes.** A
configured peer that answers (`200`, over the URL and TLS identity the
operator configured, to this box's key) that it is the primary of a higher
epoch, but gives no `epoch_started_after_seq`, or whose fence is refused, is
certain evidence of a second primary. This is the one probe outcome that
fails closed: `replication/state.json` records `newer_primary_seen`, every
journalled write is refused with `409` (`code: "newer_primary_seen"`,
`primary` and `epoch` naming the peer), reactions stop, and the warning and
attention item say why. Nothing else may move the box's epoch or its
replicated data either: a restore (refused before it changes a file, the
HTTP route with `409 newer_primary_seen`), an epoch marker, or leaving
replication. It ends when the box is fenced (by hand, or by a
later probe that can fence it) or when a person who knows this box is the
primary runs `python -m object_replication confirm-primary --base-dir <data
dir> --yes`. That lasts only until the next probe while the peer
still answers as a newer primary: the lasting fix is to remove or correct it
in `DBBASIC_REPLICATION_PEERS` (or to fence this box, if the peer is right). A peer at the same or a lower epoch, one that cannot be reached,
and one that refuses the key never hold writes. The answer is trusted as far
as a fence is: anyone who could forge it could already fence the box.

The probe runs in the daemon; each run is recorded in
`replication/probe.json`, so the server shows it too. `GET
/admin/replication` on a primary or fenced box, and `python -m
object_replication status --base-dir <data dir>`, include:

```json
"probe": {"configured": true, "peers": ["https://new.example"],
          "interval_seconds": 15, "last_run_at": "2026-12-05T22:06:05Z",
          "last_result": "unreachable",
          "last_peers": {"https://new.example": {"outcome": "unreachable",
                         "role": null, "epoch": null, "detail": "..."}},
          "problem": "https://new.example: unreachable (...)"}
```

`last_result` is the worst of the peers' outcomes: `fenced`,
`newer_primary` (writes held, above), `key_unreadable`, `auth_refused`
(`401`/`403`), `unreachable`, `refused` (an answer that is not a status),
`split_primary` (a primary of the same epoch) or `answered`; `null` when no
probe has run. A peer's `role` is shown only when it is a known role and its
`epoch` only when it is a whole number; `problem` also says when the probe
has stopped running.
`configured: false` means no `DBBASIC_REPLICATION_PEERS`. `status` also
prints `unfenceable_warning`. The daemon prints the warning as a banner on
stderr each time it changes. Every outcome is an ops event under `replication`; a fenced box
holds an urgent attention item until it rejoins. A fenced box also refuses package
installs, and so does a box whose `replication/state.json` cannot be read
(whether it is fenced cannot be told).

**A primary with followers and no peers.** A primary that has active
replication keys but no `DBBASIC_REPLICATION_PEERS` cannot be fenced by
anything, so it warns: a banner at every start naming the risk and the
settings, `no_peers_warning` on `GET /admin/replication` (null when it does
not hold), an urgent attention item (`replication_no_peers`, kept by the
daemon) and one `no_peers` ops event per process. It still takes writes: it
cannot tell a restart after a promotion from a healthy restart with a
follower that is down, and refusing every such start would be an outage.
Revoked keys do not count, so a box that once tried replication is quiet. A
box that is fenced by hand on purpose sets
`DBBASIC_REPLICATION_NO_PEERS_OK=true`. That setting does not silence a probe that
is configured but cannot run.

Answers (admin token, `POST`, same-origin only; any other method is `405`):

```json
{"status": "ok", "role": "primary", "epoch": 4, "started_after_seq": 5120,
 "chain": "<hash>", "old_primary": "https://old.example", "resumed": false,
 "reaction_cursors": {...}, "next_steps": ["..."]}
{"status": "ok", "role": "fenced", "changed": true,
 "fenced_by": {"primary": "https://new.example", "epoch": 4, "how": "operator", ...},
 "set_aside": {"count": 10, "first_seq": 5121, "last_seq": 5130, "exact": true, ...}}
{"status": "ok", "role": "follower", "primary": "https://new.example",
 "from_role": "fenced", "next_steps": ["..."]}
{"status": "error", "code": "confirmation_required", "error": "..."}
```

Refusal codes (`409`): `confirmation_required`, `not_follower`,
`no_position`, `epoch_differs`, `not_promotable`, `pending_entry` (the entry
the follower was storing when it stopped cannot be checked; `force` promotes
anyway), `primary_elsewhere`, `split_batch` (a write the follower stored
only part of could not be undone), `busy`, `set_aside_not_exact`,
`not_fenced`, `floors_differ`, `replication_state`; a malformed body is `400`.
A write to a box holding for a newer primary is `409` `newer_primary_seen`.

## Collections

```http
GET /collections
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collections": [
    {
      "name": "site",
      "object_count": 2,
      "file_count": 1,
      "state_object_count": 1,
      "log_object_count": 1,
      "has_records": true,
      "owners": ["system"],
      "kinds": {"system": 2},
      "permission": {
        "access_mode": "role_based",
        "rule_count": 1,
        "allow_count": 1,
        "deny_count": 0,
        "require_count": 0,
        "actions": ["execute", "read"],
        "principals": ["role:admin"]
      }
    }
  ],
  "count": 1,
  "user_objects": [
    {
      "owner": "42",
      "object_count": 1,
      "file_count": 0,
      "state_object_count": 0,
      "log_object_count": 0,
      "objects": [
        {
          "object_id": "u_42_tools_export",
          "path": "users/42/tools_export.py",
          "owner": "42",
          "kind": "user",
          "state_count": 0,
          "has_logs": false,
          "file_count": 0
        }
      ]
    }
  ]
}
```

A system or package object belongs to the collection its id starts with
(`site_home` to `site`). A user object `u_<id>_<name>` is a member of no
collection, whatever its name: it is not counted in any entry of
`collections` (`object_count`, `file_count`, `owners`, `kinds`, the detail
route's `objects`) and is not governed by a collection's allow rules (see
[permissions-model.md "Sharing"](permissions-model.md#sharing)). User objects
are summarised per owner under `user_objects` (empty when there are none);
`owner` is the user id as a string, as in `GET /objects`. `count` counts
`collections` only. Before this, `u_42_tools_export` was listed inside
`tools` with owners `["42", "system"]`.

Which names are collections has not changed: the name a user object's
`<name>` starts with is still a known collection (`u_42_deals` keeps `deals`
listed, now with `object_count` 0 unless system objects share the name), so
record and schema routes for it answer as before.

Read one collection with object details:

```http
GET /collections/{collection}
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collection": {
    "name": "site",
    "object_count": 1,
    "file_count": 0,
    "state_object_count": 0,
    "log_object_count": 0,
    "has_records": false,
    "owners": ["system"],
    "kinds": {"system": 1},
    "permission": {
      "access_mode": "role_based",
      "rule_count": 0,
      "allow_count": 0,
      "deny_count": 0,
      "require_count": 0,
      "actions": [],
      "principals": []
    },
    "objects": [
      {
        "object_id": "site_home",
        "path": "site/home.py",
        "owner": "system",
        "kind": "system",
        "state_count": 0,
        "has_logs": false,
        "file_count": 0
      }
    ]
  }
}
```

Collections are a derived view over object source IDs, source folders, object
state/files/log presence, record-file presence, and permission rules. The server
does not store a separate collection table yet. This keeps the existing
`/objects` contract stable while giving tools such as Scroll a cleaner grouping
API.

The public server keeps collection summary routes read-only and admin-token
gated for now (an admin session too, under
`DBBASIC_ENABLE_SESSION_ADMIN_GATES`). A request with no credential, or one
nobody could verify, gets `401` `"Unauthorized"`; a signed-in user who is
not the operator gets `403` with
`"Collection listing is operator-only: ..."` (or `"Collection detail ..."`).
Missing collections return `404`; unsafe collection names return `400`.

## Collection Records

**Every field value in a record is a string**, whatever its schema `type`: an
`integer` written as `500` is returned as `"500"` and a `boolean` as `"true"` or
`"false"` (storage is TSV). Clients convert with the field `type` from
`GET /api/schema/{collection}`; see [What a record looks like on the
wire](package-authoring.md#what-a-record-looks-like-on-the-wire).

List records:

```http
GET /collections/{collection}/records?limit=100&offset=0
Authorization: Token <token>
```

By default this route is admin-token gated. If
`DBBASIC_ENABLE_PERMISSION_AUDIT=true` or
`DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true` is set, the route uses the
persisted permission policy instead. Enforcement uses the `read` action with the
collection name, applies row filters before `limit` / `offset`, and redacts
fields according to the matching decision.

Response:

```json
{
  "status": "ok",
  "collection": "contacts",
  "records": [
    {
      "id": "c1",
      "first_name": "Ada",
      "last_name": "Lovelace"
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

Narrowing the list. Every query parameter other than `limit` and `offset` is
a **field filter**, applied after the permission row filter (so it can only
narrow what the caller may already read): `?status=open` (equality), or
`?amount_cents.gte=1000` with an operator suffix (`eq`, `ne`, `in`, `gte`,
`lte`, `gt`, `lt`; `in` takes a comma-separated list, at most 50 values). An
unknown field, an unknown operator, a field the caller may not read, or a value
the field's type refuses is `400` with `"code": "invalid_filter"` and the
offending name in `"param"`. The ordered operators compare date and datetime
values as UTC instants (no offset is UTC, a date alone is UTC midnight), so
`?created_at.gte=2026-01-01` matches the server's `...Z` stamps; a row whose
value is blank matches no ordered filter.
Whether a field may be read can also differ from
row to row (an own-rows rule with no field list beside a role rule that lists
fields, or a schema field hidden from a row's owner): a filter on a field
matches a row only when the caller may read that field on that row, so a row
that comes back with the field removed is never in a filter's answer, whatever
the operator (`ne` included). An admin role is not narrowed this way.
In particular **there is no `?search=` parameter**:
`GET /collections/contacts/records?search=ann` is refused as an unknown field,
and the error says so. Text search is a separate route,
`GET /api/search?q=ann&collections=contacts`, over the fields the schema lists
under `search.fields`. `q` and `sort` are reserved names on the records route
and are ignored (they are not errors and they do not search or sort). Filtering
can be switched off with `DBBASIC_ENABLE_FILTERING=false`, in which case the
parameters are ignored.

Read one record:

```http
GET /collections/{collection}/records/{record_id}
Authorization: Token <token>
```

The detail route is also admin-token gated by default. With permission
enforcement enabled, the server loads the record, checks the same `read`
permission against that record, and then applies field allow/deny rules before
returning it.

Response:

```json
{
  "status": "ok",
  "collection": "contacts",
  "record": {
    "id": "c1",
    "first_name": "Ada",
    "last_name": "Lovelace"
  }
}
```

Record files live under:

```text
data/collections/{collection}/records.tsv
```

The TSV file must have a header row and an `id` column. Values are returned as
strings.

For new DBBASIC-created records, the server generates a UUIDv4 `id` when the
request omits one. During migrations, imported rows may preserve legacy integer
or slug IDs for compatibility, but new public routes and generated UI should
not assume sequential IDs.

Create one record:

```http
POST /collections/{collection}/records
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "first_name": "Grace",
  "last_name": "Hopper"
}
```

Response:

```json
{
  "status": "ok",
  "collection": "contacts",
  "record": {
    "id": "8c2d4de7-89fe-45f7-9cf9-f0f42610e7be",
    "first_name": "Grace",
    "last_name": "Hopper"
  }
}
```

Successful creates return `201`. Explicit record IDs are still accepted for
imports and compatibility. Duplicate record IDs return `409`.

Update one record:

```http
PUT /collections/{collection}/records/{record_id}
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "last_name": "Lovelace",
  "email": "ada@example.com"
}
```

The record `id` cannot be changed.

Delete one record:

```http
DELETE /collections/{collection}/records/{record_id}
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collection": "contacts",
  "record": {
    "id": "c1",
    "first_name": "Ada",
    "last_name": "Lovelace"
  },
  "deleted": true
}
```

Missing collections or records return `404`; unsafe collection, record, or field
names return `400`. Missing subscription entitlements can return
`402 Payment Required` when the active policy requires them. By default all
record mutations require the admin token. With
`DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true`, mutations can also be authorized
by persisted policy rules using `create`, `update`, and `delete`.

Write answers. With enforcement on, the `record` a create, update or delete
answers with is the row as the caller's own `GET` of it would show it: the same
`read` decision and the same field redaction (a rule's `fields` /
`denied_fields`, schema-hidden fields). A caller allowed to write a row but not
to read it gets `{"id": "..."}` and nothing else, and an update's answer then
has no `_rev` either (a `GET` would not answer). The write itself is unchanged.
The admin token, and every caller with enforcement off or in audit mode, gets
the stored row as before. Until 2026-12 these answers carried the whole stored
row, which handed back fields the same caller's `GET` hides; a client that
relied on that (reading back a field it may write but not read) should stop.

A collection whose schema declares a pre-write hook (`hooks.before_write`,
see [`validation-and-logic.md`](validation-and-logic.md)) runs it on `POST`,
`PUT` and `DELETE`, after the permission check. A refusal is the hook's own
4xx status (or `503` when the hook could not read what it gates on; any
other status it gives is sent as `400`) and message with
`"code": "hook_rejected"`; a hook that is missing,
raises, or answers outside its contract is a `500` with
`"code": "hook_failed"`. Either way nothing is written or deleted:

```json
{
  "status": "error",
  "error": "This time entry is approved and cannot be deleted.",
  "code": "hook_rejected"
}
```

A collection whose schema declares `unique` constraints refuses a `POST` or
`PUT` that would give a second record a key another record holds. The check
runs inside the write lock, so of two overlapping requests exactly one
succeeds. The refusal is a `409`:

```json
{
  "status": "error",
  "error": "Another usage_events record already has this event_id for the same owner_id; event_id is unique in usage_events.",
  "code": "unique_violation",
  "fields": ["event_id"],
  "scope": ["owner_id"]
}
```

`fields` and `scope` are the constraint's, so a client can say which input to
change. The record that holds the key is not identified. A client retrying a
create it is not sure landed can treat this `409` as "it landed".

A collection whose schema declares `locked_when` rules refuses a `PUT` that
changes a frozen field of a record in a settled state, and a `DELETE` of one.
The check reads the stored record inside the write lock, and no caller is
exempt, the admin token included. The refusal is a `409`:

```json
{
  "status": "error",
  "error": "This time_logs record is locked while status is approved: duration_seconds cannot be changed.",
  "code": "record_locked",
  "fields": ["duration_seconds"]
}
```

`fields` are the frozen fields the update tried to change; it is `[]` for a
refused `DELETE`.

If `data/schemas/{collection}.json` exists, `POST` and `PUT` mutations validate
known fields before the TSV write. Required fields, create defaults, basic
scalar types, enum values, length/numeric/pattern rules, and computed/read-only
fields are enforced by the server. Unknown fields are still accepted so tools
can add data before a schema is complete.

When `DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true`, schema field permissions are
also enforced for collection records. Fields resolved as `hidden` are removed
from `GET` responses. Submitted fields resolved as `read` or `hidden` are
rejected with `403`:

```json
{
  "status": "error",
  "error": "Record field 'margin' is not editable for this subject",
  "code": "forbidden",
  "denied_fields": ["margin"]
}
```

Read collection record change history:

```http
GET /collections/{collection}/changes?limit=100&offset=0
Authorization: Token <token>
```

Read change history for one record:

```http
GET /collections/{collection}/records/{record_id}/changes?limit=100&offset=0
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collection": "contacts",
  "record_id": "c1",
  "changes": [
    {
      "change_id": "0f8b5e96-d8b5-4a0d-8b7d-c3c2e2092d24",
      "timestamp": "2026-06-29T12:00:00+00:00",
      "collection": "contacts",
      "record_id": "c1",
      "action": "update",
      "actor": "admin",
      "message": "Updated record",
      "changed_fields": ["name"],
      "before": {"id": "c1", "name": "Ada"},
      "after": {"id": "c1", "name": "Ada Lovelace"}
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

Successful `POST`, `PUT`, and `DELETE` record mutations append JSONL entries
under:

```text
data/record_changes/{collection}/changes.jsonl
```

This is the durable audit and admin-history surface. When record events are
enabled, successful `POST`, `PUT`, and `DELETE` mutations also publish
`collection.record.created`, `collection.record.updated`, and
`collection.record.deleted` events from the same change entry.

## Events

Events are the daemon-compatible notification surface for triggers, listeners,
webhooks, and future worker-style objects. They are intentionally separate from
record change history. Change history is the durable audit trail; events are the
delivery queue.

Collection record mutations publish metadata-only events by default. Set
`DBBASIC_ENABLE_RECORD_EVENTS=false` to turn that off. Event payloads include
the change id, collection, record id, action, actor, timestamp, and changed
field names; they intentionally do not copy full `before` or `after` snapshots
until subscriber permissions are enforced.

The current endpoints are admin-gated:

```http
GET /events?event_type=collection.record.created&limit=100&offset=0
DELETE /events?keep_count=1000&keep_seconds=604800
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "events": [
    {
      "id": "789f0c18-7845-4620-a2b0-8bbad752f91b",
      "event_type": "collection.record.created",
      "payload": {
        "change_id": "0f8b5e96-d8b5-4a0d-8b7d-c3c2e2092d24",
        "collection": "contacts",
        "record_id": "c1",
        "action": "create",
        "actor": "admin",
        "timestamp": "2026-06-29T12:00:00Z",
        "changed_fields": ["id", "name"]
      },
      "source": "record_changes",
      "actor": "admin",
      "timestamp": 1782734400,
      "created_at": "2026-06-29T12:00:00Z"
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

Publish one event:

```http
POST /events
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "event_type": "collection.record.created",
  "source": "record_changes",
  "payload": {"collection": "contacts", "record_id": "c1"}
}
```

Successful publishes return `201`.

Prune the delivery queue:

```http
DELETE /events?keep_count=1000&keep_seconds=604800
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "retention": {
    "deleted": 12,
    "kept": 1000,
    "scanned": 1012,
    "protected": 1,
    "corrupt_deleted": 0,
    "keep_count": 1000,
    "keep_seconds": 604800
  }
}
```

`keep_count=0` disables count-based pruning. `keep_seconds=0` disables
age-based pruning. Subscriptions are never deleted by event pruning, and the
event referenced by a subscription `last_event_id` is protected to avoid
surprise replay. Failed delivery attempts are protected too, so the daemon and
Scroll can still see the pending retry event. Configure the default
publish/daemon cleanup policy with `DBBASIC_EVENT_KEEP_COUNT` and
`DBBASIC_EVENT_KEEP_SECONDS`.

Subscriptions are stored in the same daemon-compatible `events` object state:

```http
GET /events/subscriptions?event_type=collection.record.created
POST /events/subscriptions
DELETE /events/subscriptions?event_type=collection.record.created&subscriber_id=scroll
Authorization: Token <token>
```

Create or replace a subscription:

```json
{
  "event_type": "collection.record.created",
  "subscriber_id": "scroll",
  "callback_url": "https://example.com/hooks/dbbasic"
}
```

Response:

```json
{
  "status": "ok",
  "subscription": {
    "id": "scroll",
    "event_type": "collection.record.created",
    "callback_url": "https://example.com/hooks/dbbasic",
    "created_at": 1782734400,
    "created_at_iso": "2026-06-29T12:00:00Z",
    "created_by": "admin",
    "last_event_id": null,
    "delivery": {
      "status": "idle",
      "attempts": 0,
      "successes": 0,
      "failures": 0,
      "last_attempted_event_id": null,
      "last_attempt_at": null,
      "last_attempt_at_iso": null,
      "last_success_event_id": null,
      "last_success_at": null,
      "last_success_at_iso": null,
      "last_failure_event_id": null,
      "last_failure_at": null,
      "last_failure_at_iso": null,
      "last_status_code": null,
      "last_error": null
    }
  }
}
```

The daemon updates `delivery` after each callback attempt. Successful delivery
sets `status=ok` and advances `last_event_id`; failed delivery sets
`status=failed`, records the last error/status, and leaves `last_event_id`
unchanged so the event can be retried.

Delivery status is exposed separately so Scroll and operator dashboards can
show pending, delivered, and failed work without loading event payloads or
callback secrets:

```http
GET /events/deliveries?event_type=collection.record.created&pending=true
GET /events/deliveries?delivery_status=failed
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "deliveries": [
    {
      "id": "scroll",
      "subscriber_id": "scroll",
      "event_type": "collection.record.created",
      "callback_url_present": true,
      "pending": true,
      "pending_count": 2,
      "last_event_id": null,
      "next_pending_event": {
        "id": "789f0c18-7845-4620-a2b0-8bbad752f91b",
        "event_type": "collection.record.created",
        "source": "record_changes",
        "actor": "admin",
        "timestamp": 1782734400,
        "created_at": "2026-06-29T12:00:00Z"
      },
      "latest_pending_event": {
        "id": "98b9fd7c-9e38-48a6-9134-153473c0172a",
        "event_type": "collection.record.created",
        "source": "record_changes",
        "actor": "admin",
        "timestamp": 1782734460,
        "created_at": "2026-06-29T12:01:00Z"
      },
      "delivery": {
        "status": "failed",
        "attempts": 1,
        "successes": 0,
        "failures": 1,
        "last_attempted_event_id": "789f0c18-7845-4620-a2b0-8bbad752f91b",
        "last_attempt_at": 1782734401,
        "last_attempt_at_iso": "2026-06-29T12:00:01Z",
        "last_status_code": 500,
        "last_error": "callback failed"
      }
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

`callback_url` is redacted by default. Trusted detail views may request
`include_callback_url=true`. Event payloads are also excluded by default; use
`include_events=true&event_limit=10` only for trusted operator/detail views.

## Packages

Packages are DBBASIC bundles: objects, schemas, permissions, seed data, and
migrations collected under one package directory. GitHub can host the source,
but Scroll/Object Server should inspect and later install packages through the
DBBASIC API so backups, dry-runs, changelogs, and rollback points stay part of
the object loop.

The first public package surface can list packages, return dry-run plans, and
perform conservative installs when both admin auth and the explicit package
install flag are enabled. Dry-runs and installs append compact package changelog
rows so operators can see which packages were reviewed, installed, or rejected.

Package directory shape:

```text
packages/{package_id}/
  dbbasic-package.json
  objects/
  schemas/
  permissions/
  seed/
  migrations/
```

List packages:

```http
GET /packages
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "packages": [
    {
      "id": "hello-world",
      "name": "Hello World",
      "version": "0.1.0",
      "description": "Small package proving DBBASIC package discovery and dry-run planning.",
      "status": "available",
      "installed": false,
      "installed_version": null,
      "object_count": 1,
      "schema_count": 0,
      "permission_count": 0,
      "seed_count": 0,
      "migration_count": 0,
      "dependency_count": 0
    }
  ],
  "count": 1
}
```

`status` is always `"available"`: the package is in the catalog, which says
nothing about this box. `installed` says whether this box has installed it (the
package has a recorded install baseline, the same record `GET /packages/{id}`
reports under `provenance` and `GET /admin/status` counts from), and
`installed_version` is the version that install recorded, or `null`. It can
differ from `version`, which is what the catalog offers now. One directory read
answers for the whole listing. The `provenance` of `GET /packages/{id}` carries
the same two fields.

Read one manifest:

```http
GET /packages/{package_id}
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "package": {
    "id": "hello-world",
    "name": "Hello World",
    "version": "0.1.0",
    "description": "Small package proving DBBASIC package discovery and dry-run planning.",
    "compatibility": {"object_server": ">=0.0.1"},
    "dependencies": [],
    "objects": [
      {"id": "hello_world", "path": "objects/hello/world.py"}
    ],
    "schemas": [],
    "permissions": [],
    "seed": [],
    "migrations": []
  }
}
```

Dry-run a future install/update:

```http
GET /packages/{package_id}?dry_run=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "dry_run": {
    "package": {
      "id": "hello-world",
      "name": "Hello World",
      "version": "0.1.0",
      "description": "Small package proving DBBASIC package discovery and dry-run planning.",
      "status": "available",
      "object_count": 1,
      "schema_count": 0,
      "permission_count": 0,
      "seed_count": 0,
      "migration_count": 0,
      "dependency_count": 0
    },
    "mode": "dry_run",
    "install_enabled": false,
    "safe_to_install": true,
    "objects": [
      {
        "id": "hello_world",
        "path": "objects/hello/world.py",
        "exists": true,
        "action": "create",
        "installed": false
      }
    ],
    "schemas": [],
    "permissions": [],
    "seed": [],
    "migrations": [],
    "warnings": []
  },
  "change": {
    "change_id": "0a34c2e6-3144-4900-8f99-fd7c7ec77c61",
    "timestamp": "2026-06-30T12:00:00+00:00",
    "package_id": "hello-world",
    "package_version": "0.1.0",
    "action": "dry_run",
    "actor": "admin",
    "message": "Dry run package install",
    "details": {
      "safe_to_install": true,
      "install_enabled": false,
      "objects": {"create": 1},
      "schemas": {},
      "permissions": {},
      "seed": {},
      "migrations": {},
      "warnings": []
    }
  }
}
```

Install a reviewed package:

```http
POST /packages/{package_id}/install
Authorization: Token <token>
Content-Type: application/json

{"allow_replace": false}
```

Package installs require:

```text
DBBASIC_ADMIN_TOKEN=...
DBBASIC_ENABLE_PACKAGE_INSTALLS=true
```

The first install implementation is deliberately narrow:

- object files are written under the configured object root
- schema JSON is validated and written under `data/schemas/`
- seed TSV is written only when `data/collections/{collection}/records.tsv`
  does not already exist
- replacing objects or schemas requires `{"allow_replace": true}`
- package permission rules are merged into the policy: rules the package has
  withdrawn are retired first, then the rules it ships are appended. The
  response's `permission_retractions` lists every rule already in the policy
  that the install removed (`status: "removed"`), handed to another package
  that still ships it (`"reassigned"`), or left in place and wants a person's
  attention (`"kept"`), each with `because`, `why` and the whole `rule`. The
  dry run carries the same list without `status`. An install that retires
  nothing returns `[]`
- package migrations are rejected until run semantics are explicit
- a runtime restore point is created before any live object, schema, or seed
  file is changed, unless the body names an existing backup (below)

Optional body field `restore_point` (string) names an existing archive in the
backups directory, by the `id` that `GET /admin/backups` lists. When given, no
new archive is written: the install result's `restore_point` and the package
change log record that archive (same `path`, `format_version`, `created_at`,
`files`, `bytes`, `warnings` shape, read from the archive's manifest), so
`POST /packages/{id}/restore` works against it. When absent, behaviour is
unchanged. Errors, all before anything is written (no change-log entry
either): `400` when the value is not a string or not a plain backup id
(`*.tar.gz` with no `/`, `\` or `..`); `409` when no such archive exists or it
is not a readable runtime backup. The route stays admin-gated.

```http
POST /packages/{package_id}/install
{"allow_replace": true, "restore_point": "20261128T101500Z-manual.tar.gz"}
```

Response:

```json
{
  "status": "ok",
  "install": {
    "package": {
      "id": "hello-world",
      "name": "Hello World",
      "version": "0.1.0",
      "description": "Small package proving DBBASIC package discovery and dry-run planning.",
      "status": "available",
      "object_count": 1,
      "schema_count": 0,
      "permission_count": 0,
      "seed_count": 0,
      "migration_count": 0,
      "dependency_count": 0
    },
    "mode": "install",
    "install_enabled": true,
    "allow_replace": false,
    "safe_to_install": true,
    "objects": [
      {
        "id": "hello_world",
        "path": "objects/hello/world.py",
        "exists": true,
        "action": "create",
        "installed": false,
        "status": "written",
        "destination": "hello/world.py"
      }
    ],
    "schemas": [],
    "permissions": [],
    "seed": [],
    "migrations": [],
    "warnings": [],
    "restore_point": {
      "path": "data/backups/20260630T120100Z-package-hello-world.tar.gz",
      "format_version": 1,
      "created_at": "2026-06-30T12:01:00Z",
      "files": 14,
      "bytes": 12345,
      "warnings": []
    }
  },
  "changes": {
    "requested": {
      "change_id": "c0c3f4a6-8b10-47cb-8309-b381354f6cc0",
      "action": "install_requested"
    },
    "installed": {
      "change_id": "c77681de-5b1e-4a5e-adc9-16701ca230f5",
      "action": "installed"
    }
  },
  "restore_point": {
    "path": "data/backups/20260630T120100Z-package-hello-world.tar.gz",
    "format_version": 1,
    "created_at": "2026-06-30T12:01:00Z",
    "files": 14,
    "bytes": 12345,
    "warnings": []
  }
}
```

Restore a package install restore point. It is two steps when the restore
changes the permission policy. First preview (writes nothing, logs nothing):

```http
POST /packages/{package_id}/restore
Authorization: Token <token>
Content-Type: application/json

{"change_id": "c77681de-5b1e-4a5e-adc9-16701ca230f5", "preview": true}
```

```json
{
  "status": "ok",
  "preview": true,
  "package_id": "hello-world",
  "restore_point": {"path": "data/backups/20260630T120100Z-package-hello-world.tar.gz"},
  "from_change": {"change_id": "c77681de-5b1e-4a5e-adc9-16701ca230f5", "action": "installed"},
  "policy_diff": {
    "changed": true,
    "loosens": true,
    "counts": {"loosens": 1, "tightens": 0, "neutral": 0},
    "changes": [
      {
        "kind": "rule_removed",
        "effect": "loosens",
        "text": "deny role:editor delete on collection notes",
        "before": {"effect": "deny", "principal": "role:editor", "actions": ["delete"], "collection": "notes"}
      }
    ]
  },
  "policy_diff_hash": "sha256:3f1c...",
  "policy_diff_text": "Policy difference (now -> after the restore): 1 loosen, 0 tighten, 0 other.\nWARNING: this restore LOOSENS permissions: ..."
}
```

`kind` is one of `rule_added`, `rule_removed`, `rule_changed` (`before` and
`after`), `rules_reordered`, `access_mode`, `admin_role_added`,
`admin_role_removed`, `user_role_added`, `user_role_removed`, `role_added`,
`role_removed`, `role_changed`, `field_permissions`; `effect` is `loosens`,
`tightens` or `neutral`. Then apply, sending back the hash of the
difference that was shown:

```http
POST /packages/{package_id}/restore
Authorization: Token <token>
Content-Type: application/json

{"change_id": "c77681de-5b1e-4a5e-adc9-16701ca230f5", "confirm": "restore-runtime",
 "policy_diff_hash": "sha256:3f1c..."}
```

`409` when the policy changes and no `policy_diff_hash` was sent, when the
hash is not that of the difference now (the policy or the snapshot changed
since the preview), or when the difference cannot be computed (a policy or a
schema that does not parse: fail closed, nothing is restored); the body
carries `policy_diff` and `policy_diff_hash` when they could be computed, and
a `failed` package change is logged. A restore that changes no policy needs
no hash. See [backup-restore.md](backup-restore.md#the-policy-difference-comes-first).

Package restore requires:

```text
DBBASIC_ADMIN_TOKEN=...
DBBASIC_ENABLE_PACKAGE_RESTORE=true
```

The change id must point at a recorded package change with restore-point
metadata. The server restores that runtime snapshot with overwrite and
prune-extra enabled, then appends `restore_requested` and `rolled_back` package
change rows. This is intentionally a whole-runtime rollback, not a selective
package uninstall, and the restore path must live under the configured backup
directory.

It never rewinds a history. The permission audit log, the identity registry
and every history store (`data/versions/`, `source_changes/`,
`schema_versions/`, `record_changes/`, `package_changes/`, `file_changes/`,
`logs/`) are kept as they are on disk, and the restore is added to each
history it touches as a new entry naming the actor, the time and the
snapshot; `history` in the response counts them. See
[backup-restore.md](backup-restore.md#restore-points) for the full table.

Response:

```json
{
  "status": "ok",
  "restore": {
    "backup_path": "data/backups/20260630T120100Z-package-hello-world.tar.gz",
    "objects_dir": "objects",
    "data_dir": "data",
    "files": 14,
    "bytes": 12345,
    "overwritten": true,
    "pruned_files": 3,
    "pruned_dirs": 2
  },
  "restore_point": {
    "path": "data/backups/20260630T120100Z-package-hello-world.tar.gz",
    "format_version": 1,
    "created_at": "2026-06-30T12:01:00Z",
    "files": 14,
    "bytes": 12345,
    "warnings": []
  },
  "from_change": {
    "change_id": "c77681de-5b1e-4a5e-adc9-16701ca230f5",
    "action": "installed"
  },
  "policy_diff": {"changed": true, "loosens": true, "counts": {"loosens": 1, "tightens": 0, "neutral": 0}, "changes": ["..."]},
  "policy_diff_hash": "sha256:3f1c...",
  "history": {
    "source_versions": 2,
    "source_changes": 1,
    "schema_versions": 0,
    "record_changes": 3,
    "file_changes": 0,
    "failed": 0,
    "errors": []
  },
  "changes": {
    "requested": {
      "change_id": "9fd9b09c-22bf-41c2-b6ee-3a96ca195fef",
      "action": "restore_requested"
    },
    "rolled_back": {
      "change_id": "9a63dcde-ec78-426b-8787-f1e8ec401190",
      "action": "rolled_back"
    }
  }
}
```

Read package changelog:

```http
GET /packages/{package_id}/changes?limit=100&offset=0
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "package_id": "hello-world",
  "changes": [
    {
      "change_id": "0a34c2e6-3144-4900-8f99-fd7c7ec77c61",
      "timestamp": "2026-06-30T12:00:00+00:00",
      "package_id": "hello-world",
      "package_version": "0.1.0",
      "action": "dry_run",
      "actor": "admin",
      "message": "Dry run package install",
      "details": {
        "safe_to_install": true,
        "install_enabled": false,
        "objects": {"create": 1},
        "schemas": {},
        "permissions": {},
        "seed": {},
        "migrations": {},
        "warnings": []
      }
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

Package ids are route-safe lowercase names such as `hello-world` or
`crm-starter`. Package manifests use relative paths only. Absolute paths,
`..`, null bytes, unsupported permission/migration writes, and unsafe
source/data destinations are rejected at this layer.

## Schemas

```http
GET /schemas
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "schemas": [
    {
      "name": "invoices",
      "title": "Invoices",
      "source": "manual",
      "version": 1,
      "field_count": 4
    }
  ],
  "count": 1
}
```

Read one schema:

```http
GET /schemas/{collection}
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "message": "Schema saved as history entry 1; the schema's own version field is 1",
  "version_id": 1,
  "collection": "invoices",
  "schema": {
    "name": "invoices",
    "title": "Invoices",
    "source": "manual",
    "version": 1,
    "fields": [
      {
        "name": "customer_id",
        "type": "relation",
        "required": true,
        "relation": {"collection": "contacts"},
        "validation": {"not_null": true}
      },
      {
        "name": "total",
        "type": "computed",
        "required": false,
        "computed": "sum(line_items)"
      },
      {
        "name": "cost_price",
        "type": "currency",
        "required": false,
        "permissions": {"admin": "edit", "sales": "hidden"},
        "ui": {"section": "totals"}
      }
    ],
    "field_count": 3
  }
}
```

Replace one manual schema:

```http
PUT /schemas/{collection}
Content-Type: application/json
Authorization: Token <token>
```

Request:

```json
{
  "schema": {
    "title": "Invoices",
    "ui": {"default_view": "form"},
    "views": [{"name": "invoice_admin", "type": "form"}],
    "fields": [
      {
        "name": "invoice_date",
        "type": "date",
        "required": true,
        "layout": {"column": 1}
      },
      {
        "name": "margin",
        "type": "currency",
        "permissions": {"admin": "edit", "sales": "hidden"}
      }
    ]
  }
}
```

Response:

```json
{
  "status": "ok",
  "schema": {
    "name": "invoices",
    "title": "Invoices",
    "source": "manual",
    "version": 1,
    "fields": [
      {"name": "invoice_date", "type": "date", "required": true},
      {
        "name": "margin",
        "type": "currency",
        "required": false,
        "permissions": {"admin": "edit", "sales": "hidden"}
      }
    ],
    "field_count": 2,
    "ui": {"default_view": "form"},
    "views": [{"name": "invoice_admin", "type": "form"}]
  }
}
```

The answer also carries `warnings`: a list, empty when there is nothing to
say, of what was saved as written but looks like a mistake (a role in a
field's `permissions` that nobody holds, stored columns the schema does not
declare). Each entry has `collection`, `field`, `key`, `message`, `today`,
`fix`, `"serious": false` and `"kind": "warning"`. Nothing is refused for
them; `GET /permissions/status` lists the same entries for every schema under
`schemas.warnings`. See
[permissions-model.md](permissions-model.md#saving-a-policy-is-checked-reading-one-is-not)
("Schema warnings").

A schema may say `"additional_fields": "refuse"`: a create or update that
names a field the schema does not declare is then `400`, naming the field.
The default, `"allow"`, stores it. Any other value is refused at save.

List schema versions:

```http
GET /schemas/{collection}?versions=true&limit=10
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collection": "invoices",
  "versions": [
    {
      "version_id": 2,
      "timestamp": "2026-06-29T12:00:00",
      "author": "admin",
      "message": "Add margin field",
      "hash": "..."
    },
    {
      "version_id": 1,
      "timestamp": "2026-06-29T11:50:00",
      "author": "admin",
      "message": "Initial schema",
      "hash": "..."
    }
  ],
  "count": 2
}
```

Read one schema version:

```http
GET /schemas/{collection}?version=1
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "collection": "invoices",
  "version": {
    "version_id": 1,
    "timestamp": "2026-06-29T11:50:00",
    "author": "admin",
    "message": "Initial schema",
    "hash": "...",
    "content": "{...}",
    "schema": {
      "name": "invoices",
      "title": "Invoices",
      "source": "manual",
      "version": 1,
      "fields": [],
      "field_count": 0
    }
  }
}
```

Rollback is non-destructive. It creates a new latest version containing the old
schema content and then replaces the live schema file:

```http
POST /schemas/{collection}
Content-Type: application/json
Authorization: Token <token>
```

Request:

```json
{
  "action": "rollback",
  "version_id": 1,
  "author": "admin",
  "message": "Restore first invoice form"
}
```

Response:

```json
{
  "status": "ok",
  "message": "Rolled back schema to version 1",
  "version_id": 1,
  "new_version_id": 3,
  "collection": "invoices",
  "schema": {
    "name": "invoices",
    "title": "Invoices",
    "source": "manual",
    "version": 1,
    "fields": [],
    "field_count": 0
  }
}
```

Schema files live under:

```text
data/schemas/{collection}.json
data/schema_versions/{collection}/metadata.tsv
data/schema_versions/{collection}/vN.json
```

Manual schemas can be replaced through the admin-token gated `PUT` route. Writes
are atomic file replacements under `data/schemas/`, and each write records a
schema version. If a collection has no manual schema, the server may return an
empty derived schema for that collection so Scroll can still show the collection
and later attach fields. Missing schemas return `404`; unsafe schema names
return `400`.

Schema `permissions` and `ui` fields are preserved for generated admin screens.
With permission enforcement enabled, schema `permissions` also refine record
reads and writes after the broader server policy has allowed the row.

## Create Object

```http
POST /objects
Content-Type: application/json
Authorization: Token <token>
```

Request:

```json
{
  "object_id": "site_home",
  "code": "def GET(request):\n    return {\"status\": \"ok\"}\n",
  "author": "admin",
  "message": "Create home object",
  "description": "Optional client-provided description"
}
```

Response:

```json
{
  "status": "ok",
  "object_id": "site_home",
  "message": "Object created: site_home",
  "version_id": 1,
  "correlation_id": "123e4567-e89b-42d3-a456-426614174001"
}
```

Creation is intentionally gated. It requires `DBBASIC_ENABLE_SOURCE_WRITES=true`
and the same admin gate used by source updates. A configured
`DBBASIC_ADMIN_TOKEN` always works; an active DBBASIC session with an admin role
can also pass the gate only when `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`.

Clients can choose one of these creation shapes:

- `object_id` creates that exact object ID, such as `site_home`.
- `name` plus `owner_user_id` creates `u_<owner_user_id>_<name>`, such as
  `u_42_deals`.
- `name` with an admin session whose `user_id` is numeric also creates
  `u_<session_user_id>_<name>`.
- `name` without a user owner creates a system object using `name` as the object
  ID.

The first source write creates version `1`, appends a `source_create` change
entry, and the object can be executed immediately through
`GET/POST/PUT/DELETE /objects/{object_id}`. Existing object IDs return `409`.
The `description` field is stored in source-change details for tools like
Scroll.

### User objects (non-admin callers)

A signed-in user who is not the operator (for example an app user
whose `Authorization: Token <token>` an
[identity source](permissions-model.md#identity-sources) verified) creates
objects in their own namespace only:

```http
POST /objects
Authorization: Token <user-token>
Content-Type: application/json

{"name": "hello", "code": "def GET(request):\n    return {\"hi\": 1}\n"}
```

```json
{"status": "ok", "object_id": "u_1_hello", "message": "Object created: u_1_hello", "version_id": 1}
```

The source lands at `users/<user_id>/<name>.py`. The user id must be a
positive integer (it is the namespace). An explicit `object_id` or
`owner_user_id` is accepted only when it names the caller's own namespace;
any other value is `403`, never silently rewritten. `author` in the body is
ignored for non-admin callers: versions record the user id.

User source writes (create, `PUT ?source=true`, rollback,
`DELETE ?destroy=true`) need `DBBASIC_ENABLE_USER_SOURCE_WRITES=true`, a
switch separate from the operator's `DBBASIC_ENABLE_SOURCE_WRITES`. With it
off the answer is `403` naming the variable. With it on, a user write is
still refused (`403`, giving the reason) unless user objects can run
sandboxed on this host (`object_sandbox.isolation_status()`: the sandbox
launcher running workers as a separate user, Landlock ABI >= 4 and not
running as root, or the development-only
`DBBASIC_USER_CODE_ISOLATION=unsafe-dev`).

**Quotas.** A user may own at most `DBBASIC_USER_MAX_OBJECTS` objects
(default 100); creating one more is `403` with `"limit": "user_max_objects"`
and a message naming the variable. State and file quotas are enforced when
the objects run (see runtime-contract.md "Fairness and quotas"); an
over-limit `_files.put` through the object-file API is `413`.

**Concurrency.** A user's objects run at most
`DBBASIC_MAX_CONCURRENT_EXECUTIONS_PER_USER` (default 3) at a time; the next
request is `429` with `Retry-After` and `"limit": "user_object_executions"`,
for that user only. The operator is not limited this way.

**Owner rule (fail closed).** A user object `u_<id>_<name>` is read (source,
state, logs, metadata, files, versions), executed, updated, rolled back and
destroyed only by user `<id>` and by the operator. The one exception is a
user the owner shared it with, who may call the methods the share names and
nothing else (see [Sharing a user object](#sharing-a-user-object)). Every
other caller -- another user, an anonymous request, a token nobody could
verify -- gets exactly the answer a missing object gets:

```json
{"status": "error", "error": "Object not found: u_1_hello", "correlation_id": "..."}
```

with status `404`, decided from the id (and the owner's share list) before
any object file is touched, so neither the body nor the timing reveals
whether the object exists. (404 was
chosen over 403 for that reason.) This rule applies whether or not
permission enforcement is on, and runs before it; with enforcement on, the
permission engine's own checks still apply to the owner afterwards. System
objects are unaffected: their execution follows the usual permission rules
and their introspection stays admin-only.

The same rule runs first on every other path that runs an object by id: a
[site route](site-routing.md) (`site_routes` record, a `site_hosts`
`home_object` / `not_found_object`, or a host `prefix` whose convention
names land in a user namespace), `/webhooks/{name}` and
`/.well-known/dbbasic`. A non-owner gets the same `404` there, and a user
the object is shared with gets there what `/objects/{id}` gives them. A
`site_routes` or `site_hosts` record that points at an object its writer
could not run through `/objects/{id}` (the owner rule, then the policy's
`execute` decision), or at a user object its writer does not own (a share
is not enough), is refused on create and update with `403`,
`"code": "forbidden"` and `"field"` naming the column; the operator's admin
token is not asked. `POST /permissions/check` answers a non-owner subject
asking about a user object with the same 404 (`"code": "not_found"`),
unless the object is shared with that subject for what is asked.

### Sharing a user object

```http
GET    /objects/{object_id}?shares=true
PUT    /objects/{object_id}?shares=true
DELETE /objects/{object_id}?shares=true&user_id={user_id}
```

For the object's owner and the operator. Everybody else, a user the object
is already shared with included, gets the owner rule's `404`. Design,
walkthrough and the field-hiding pattern:
[user-object-sharing.md](user-object-sharing.md).

Sharing is off unless `DBBASIC_ENABLE_USER_OBJECT_SHARING=true`. While it
is off no share is honoured on any route and `PUT` is not a share route
(`shares` is an ordinary query key the object receives); `GET` and `DELETE`
still answer the owner and the operator, so shares can be read and taken
back. A `PUT ...?shares=true` on an object that has no `PUT` method answers
`403` saying sharing is disabled and naming `DBBASIC_ENABLE_USER_OBJECT_SHARING`,
not "Method PUT not supported". On a system object the key is never intercepted. The id must be the
object's own spelling, the name of its source file as `GET /objects` lists
it (`u_1_x`; not `u_01_x`, and not `u_1_X` where the filesystem ignores
case): another spelling is `400` naming the right id, and is shared with
nobody.

`PUT` shares the object with one user, or replaces that user's methods:

```json
{"user_id": 2, "methods": ["GET", "POST"]}
```

- `user_id`: a positive whole number other than the owner's. A role, an
  account, `registered` or `public` is `400`. The id is not checked against
  any user list.
- `methods`: optional, default `["GET"]`; a non-empty list drawn from `GET`,
  `POST`, `PUT`, `DELETE` (the object's own methods). Anything else is `400`.
- The object must exist (`404` otherwise).
- At most 50 users per object; one more is `403` with
  `"limit": "user_object_share_grantees"`.

```json
{
  "status": "ok",
  "object_id": "u_1_appointments",
  "sharing_enabled": true,
  "share": {"user_id": "2", "methods": ["GET", "POST"], "granted_at": "2026-12-04T10:00:00.000000Z", "granted_by": "1"},
  "shares": [
    {"user_id": "2", "methods": ["GET", "POST"], "granted_at": "2026-12-04T10:00:00.000000Z", "granted_by": "1"}
  ]
}
```

`DELETE` takes `user_id` in the query or in a JSON body and answers
`"revoked": true` (or `false` when there was no such share) with the
remaining `shares`. `GET` answers `shares` and `history`, the newest 50
audit rows for this object (of the 1000 kept per owner) (`timestamp`, `event` of `grant` / `revoke` /
`object_destroyed`, `user_id`, `methods`, `actor`, `owner_user_id`,
`correlation_id`). `granted_by` and `actor` are the owner's user id, or
`operator`.

With permission enforcement on, each of the three also passes the policy
under the action `share` (the owner fallback allows the owner; under
`"combining": "dron-1"` there is no fallback, and an `owner` rule naming no
resource, or one naming the object, is what allows them).

What a share opens: `GET` / `POST` / `PUT` / `DELETE /objects/{object_id}`
for the methods it names, with no `?source` / `?state` / `?logs` /
`?files` / `?file` / `?metadata` / `?versions` / `?version` / `?changes` /
`?source_changes` / `?schedules` / `?shares` / `?destroy` flag (on any
method) and no `{"action": "rollback"}` body, and the same methods through
a site route the owner or the operator pointed at the object. For every
other request the user gets the owner rule's `404`. Calls run the owner's
code with the caller's `_identity` and count against the owner's limits.
Destroying the object (`DELETE ?destroy=true`) removes its shares.

**A user object answering someone who is not its owner** (a user it is
shared with, or the operator), on `/objects/{id}` and through a site route:
the response carries `content-security-policy: sandbox` and
`x-content-type-options: nosniff`, no `set-cookie`, and of the object's own
headers only `content-type`, `cache-control`, `content-language` and
`content-disposition`; the object receives an empty `_cookies`; and for a
user it is shared with, an execution error's text is replaced by
`"Execution failed: the object raised an error"` (status and
`correlation_id` unchanged). Earlier releases served the operator a
customer's page unsandboxed.

**A user object and any caller, its owner included:** the response carries
`cache-control: private` (plus the object's own directives other than
`public` and `s-maxage`) and `vary: Cookie, Authorization`; a `set_cookie` naming
`dbbasic_session`, `dbbasic_visitor` or `session_id` is dropped, those
cookies are never in `_cookies`, and `_path`, `_cookies`, `_headers` and
`_raw_body` sent by the caller are removed from the request (only the site
router sets `_path` and `_cookies`). System and package objects are
unchanged.

## Execute Object

```http
GET /objects/{object_id}
POST /objects/{object_id}
PUT /objects/{object_id}
DELETE /objects/{object_id}
```

`GET` passes query parameters to the object. `POST`, `PUT`, and `DELETE` pass a
JSON body when present.

Compatibility details from the working prototype:

- `POST` merges query parameters into the JSON body without overriding body keys.
- `POST` with a non-JSON body passes raw bytes as the `body` field plus query
  parameters.
- `PUT` and `DELETE` reject invalid JSON bodies with `400`.
- request bodies over `DBBASIC_MAX_REQUEST_BYTES` are rejected with `413`.
- rate-limited requests are rejected with `429`.
- full request or object execution capacity is rejected with `503`.
- object executions over `DBBASIC_OBJECT_TIMEOUT_SECONDS` are rejected with `504`.
- `POST` with `{"action": "rollback"}` is reserved for rollback.
- `PUT /objects/{object_id}?source=true` is reserved for source updates.

Example:

```http
POST /objects/basics_counter
Content-Type: application/json
```

```json
{
  "action": "increment"
}
```

Execution responses are object-defined. The server should pass successful object
results through without wrapping them in a new envelope.

Compatibility response shapes:

- normal dicts return JSON
- dicts with `content_type` and `body` return raw HTTP responses
- `(status, headers, body)` tuples return low-level HTTP responses
- strings return `text/html; charset=utf-8`
- bytes return `application/octet-stream`

Example HTML object response:

```python
def GET(request):
    return {
        "content_type": "text/html; charset=utf-8",
        "body": "<!doctype html><h1>DBBASIC</h1>",
    }
```

Example tuple response:

```python
def POST(request):
    return (201, [("Content-Type", "text/plain")], [b"created"])
```

On server-side execution failure, return a non-2xx status with:

```json
{
  "status": "error",
  "error": "Execution failed: ..."
}
```

Future structured error fields may be added, but existing clients must still be
able to read the `error` field.

If `DBBASIC_OBJECT_TIMEOUT_SECONDS` is set above zero, the public ASGI server
runs object methods in a subprocess. When the timeout expires, the worker is
terminated and the client receives:

```http
504 Gateway Timeout
```

```json
{
  "status": "error",
  "error": "Execution failed: GET timed out for object basics_slow after 5 seconds"
}
```

The timeout is a wall-clock boundary. It is not a complete CPU or memory
sandbox. By default each call spawns a new subprocess; setting
`DBBASIC_WORKER_POOL_SIZE` above zero serves the same calls from warm worker
processes with the same responses and the same `504` behavior.

Objects named in `DBBASIC_TRUSTED_IN_PROCESS_OBJECTS` keep the fast in-process
execution path even when timeouts are enabled. This is for reviewed
server-owned objects, such as a high-traffic public homepage. Do not use it for
unreviewed user code.

## Source

```http
GET /objects/{object_id}?source=true&format=json
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "source": "def GET(request):\n    return {\"status\": \"ok\"}\n"
}
```

HTML source rendering can exist for browsers, but JSON must stay available with
`format=json` or an `Accept: application/json` request.

## Update Source

```http
PUT /objects/{object_id}?source=true
Content-Type: application/json
Authorization: Token <token>
```

Request:

```json
{
  "code": "def GET(request):\n    return {\"status\": \"updated\"}\n",
  "author": "api",
  "message": "Updated via client"
}
```

Response:

```json
{
  "status": "ok",
  "message": "Code updated to version 2",
  "version_id": 2,
  "object_id": "u_42_deals"
}
```

The update must save a source version, write the source file, and leave enough
information for clients to show the new version number.

The current public server keeps this endpoint closed by default. Local
development source writes require:

```bash
DBBASIC_ENABLE_SOURCE_WRITES=true
DBBASIC_ADMIN_TOKEN=replace-with-a-local-dev-token
```

The token value shown here is a placeholder. Real deployments must generate a
server-specific secret outside the source tree. Production code should replace
that temporary gate with the real auth and permission system before this
endpoint is exposed to users.

## State

```http
GET /objects/{object_id}?state=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "state": {
    "count": 3
  }
}
```

State is currently read from:

```text
<DBBASIC_DATA_DIR>/state/{object_id}/state.tsv
```

`DBBASIC_DATA_DIR` defaults to `data`; the Docker image sets it to
`/data/state`, so there the file is `/data/state/state/{object_id}/state.tsv`.

Rows may be `key<TAB>value` or `key<TAB>value<TAB>timestamp`. The public server
currently exposes state read-only.

## Metadata

```http
GET /objects/{object_id}?metadata=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "metadata": {
    "object_id": "basics_counter",
    "source_path": "basics/counter.py",
    "owner": "system",
    "kind": "system",
    "last_modified": 1760000000.0,
    "state_count": 1,
    "state_keys": ["count"],
    "log_count": 3,
    "file_count": 1,
    "version_count": 2
  }
}
```

The public server reports source paths relative to the object source root, not
absolute local filesystem paths. Metadata may grow over time. Existing clients
expect the top-level `metadata` field.

### Schedules

```http
GET /objects/{object_id}?schedules=true
Authorization: Token <token>
```

```json
{
  "status": "ok",
  "object_id": "u_1_hello",
  "schedules": [
    {"method": "refresh", "status": "active", "interval_seconds": 120,
     "next_run": 1700000120, "last_run": null, "run_count": 0},
    {"method": "tick", "status": "active", "interval_seconds": 300,
     "next_run": 1700000600, "last_run": 1700000300, "run_count": 2,
     "last_error": "ValueError: boom"}
  ]
}
```

The methods the object scheduled for itself with `_schedule`. Readable by the
operator and, for a user object, by its owner; anyone else gets the same `404`
as for a missing object. `last_error` appears only when the daemon recorded
one. The operator's board (`GET /daemon/scheduler/tasks`) is unchanged.

## Admin Identity Source Cache

```http
POST /admin/identity/sources/forget
Authorization: Token <admin-token>
Content-Type: application/json

{"token_hash": "<sha256 hex of the Authorization header value>"}
```

Drops one cached answer of the configured
[identity sources](permissions-model.md#identity-sources), or all of them with
`{"all": true}`, so an upstream revocation takes effect at once. Admin token
only; send exactly one of the two fields (a raw token is refused with `400`).
Response: `{"status": "ok", "forgotten": <count>}`.

## Files

```http
GET /objects/{object_id}?files=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "site_home",
  "files": [
    {
      "name": "report.txt",
      "size": 1200,
      "modified": 1760000000.0
    }
  ],
  "count": 1
}
```

Download one object-owned file:

```http
GET /objects/{object_id}?file=report.txt
Authorization: Token <token>
```

The server reads files from:

```text
data/files/{object_id}/
```

Filenames are validated before filesystem access. Empty names, absolute paths,
null bytes, and `..` traversal are rejected with `400`. Missing files return
`404`.

This public object route stays read-only for files. Scroll and operator
dashboards should use `/admin/files*` for file inventory, downloads, and the
separately gated admin write workflow.

## Logs

```http
GET /objects/{object_id}?logs=true&format=json&limit=100
GET /objects/{object_id}?logs=true&tail=100
Authorization: Token <token>
```

The admin form, `GET /admin/objects/{object_id}?logs=true`, takes the same
parameters and answers the same way. The two differ only in who may ask: the
admin form needs the admin token; the `/objects` form needs the `logs`
permission on the object, which for a user object means its owner (or the
admin token). A share never grants it. `tail` and `offset` change neither.

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "logs": [
    {
      "entry_id": "a1",
      "timestamp": "2026-01-01T00:00:00",
      "level": "DEBUG",
      "message": "GET completed successfully",
      "method": "GET",
      "status": "success",
      "duration_ms": "1.25"
    }
  ],
  "count": 1
}
```

Optional query parameters:

- `level` filters by exact log level, such as `INFO` or `ERROR`.
- `limit` defaults to `100` in the public ASGI server (`1` to `1000`).
- `offset` (`0` to `10000000`, default `0`) skips that many entries first.

Without `tail`, entries come in time order, **oldest first**: the rotated
files from oldest to newest, then the active `log.tsv`. `offset` and `limit`
are a slice of that order, so `offset=0` starts at the oldest retained entry.
Reading stops once the page is full, so a first page opens only the oldest
archive; a page near the end reads most of the history. Use `tail` to follow
a log. (Until this release the order was storage order -- `log.tsv` first,
then the archives -- which after a rotation was neither the oldest nor the
newest entries.)

The default read handles damage the same way `tail` does (below): a damaged
rotated file is skipped and named in `unreadable_files` (the key appears only
then), and a row a writer is still appending is left out until it is
complete. `?metadata=true` counts the readable entries in `log_count` and
names skipped files in `unreadable_log_files`; it still reads every retained
file to count them.

### Newest entries: `tail`

```http
GET /objects/{object_id}?logs=true&tail=50
GET /objects/{object_id}?logs=true&tail=50&offset=50
```

`tail=N` (`1` to `1000`) returns the newest `N` entries that match `level`.
Within the page they are **oldest to newest**, as `tail -n` prints them, so a
viewer appends the page below what it shows. `offset=K` skips the newest `K`
matching entries first: `offset=0` is the newest page and `offset=N` the one
before it. `tail` cannot be combined with `limit` (`400`).

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "logs": [
    {"entry_id": "8ef7fbe419ca4cf0", "timestamp": "2026-12-06T19:49:36.956Z", "level": "DEBUG", "message": "GET completed successfully"}
  ],
  "count": 1,
  "order": "oldest_first",
  "tail": 1,
  "offset": 0,
  "has_more": true,
  "next_offset": 1,
  "newest_entry_id": "8ef7fbe419ca4cf0",
  "newest_timestamp": "2026-12-06T19:49:36.956Z"
}
```

- `has_more` is `true` when an older matching entry is still on disk;
  `next_offset` is then the `offset` of the next older page, otherwise `null`.
- `newest_entry_id` and `newest_timestamp` describe the newest matching entry
  of the whole log, whatever `offset` skipped (`null` when there is none). A
  poller compares `newest_entry_id` with the one it last saw: equal means
  nothing new was written. Entry ids are random, not ordered; to fetch only
  the new entries, ask for a tail and drop the entries up to the last id seen.
- There is no total. Counting would mean decompressing every rotated file,
  which is the cost `tail` avoids. (`?metadata=true` reports `log_count`,
  which does read every retained file.)
- `unreadable_files` appears only when a rotated file could not be read (a
  damaged `.gz`). Its entries are skipped and the rest of the page is still
  served.

`tail` reads the active file from its end and opens a rotated file, newest
first, only when the newer files did not hold enough entries, so a small tail
on a long log costs about the same as on a short one. The newest row is served
once it ends in a line break: a row a writer is still appending is left out
until it is complete (so is a last row a hand edit left without a line break).
The set of files is fixed under the log
writer's lock when the read starts, so a rotation during the read neither
repeats nor drops entries. If the lock is not free within 2 seconds (a long
rotation), the read goes ahead without it and is best-effort: rows of the
rotation in progress that are in both `log.tsv` and the new archive are shown
once, matched by `entry_id` alone. The server gives every row a random
`entry_id`, but object code may set its own (`_logger.info(..., entry_id=...)`):
rows without one may then be shown twice, and distinct rows sharing one may be
shown once. This applies to the default read too. A `level` that matches
rarely can make a read go further back.

Logs are currently read from:

```text
data/logs/{object_id}/log.tsv
data/logs/{object_id}/log-*.tsv
data/logs/{object_id}/log-*.tsv.gz
```

The TSV header defines the fields. The normal fields are `entry_id`,
`timestamp`, `level`, and `message`; object code may add extra columns such as
`method`, `status`, `duration_ms`, `error_type`, `error`, or `user_id`.

The public ASGI server appends one execution log entry after each object method
run. Successful runs use `level=DEBUG` and `status=success`; failed runs use
`level=ERROR`, `status=error`, and include error fields. The endpoint itself
remains read-only.

Log storage may rotate and gzip old logs on disk. The HTTP response shape does
not change; clients still receive JSON log entries. Transport compression for
large log responses should be handled through normal HTTP compression, such as a
reverse proxy honoring `Accept-Encoding`, rather than changing this JSON shape.

## Source Changes

```http
GET /objects/{object_id}?source_changes=true&limit=100&offset=0
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "changes": [
    {
      "change_id": "123e4567-e89b-42d3-a456-426614174000",
      "timestamp": "2026-01-01T00:00:00",
      "object_id": "basics_counter",
      "action": "source_update",
      "version_id": 2,
      "from_version_id": null,
      "actor": "api",
      "message": "Updated via client",
      "correlation_id": "123e4567-e89b-42d3-a456-426614174001",
      "details": {}
    }
  ],
  "count": 1,
  "total": 1,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

History is newest first and does not include source content. Use the versions
endpoint to inspect or restore source snapshots. Source changes are the operator
activity timeline for source edits and rollbacks.

## Object Changes

```http
GET /objects/{object_id}?changes=true&kind=source&limit=100&offset=0
Authorization: Token <token>
```

This returns the normalized source/file timeline for one object. The admin
inspection equivalent is:

```http
GET /admin/objects/{object_id}?changes=true&limit=100&offset=0
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "changes": [],
  "count": 0,
  "total": 0,
  "limit": 100,
  "offset": 0,
  "has_more": false
}
```

`kind` can be omitted or set to `source` or `file`. Use `/admin/changes` when a
global activity stream needs record and package changes too.

## Versions

```http
GET /objects/{object_id}?versions=true&limit=10
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "versions": [
    {
      "version_id": 2,
      "timestamp": "2026-01-01T00:00:00",
      "author": "api",
      "message": "Updated via client",
      "hash": "..."
    }
  ],
  "count": 1
}
```

History is newest first and does not include source content.

## Specific Version

```http
GET /objects/{object_id}?version=2
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "object_id": "basics_counter",
  "version": {
    "version_id": 2,
    "timestamp": "2026-01-01T00:00:00",
    "author": "api",
    "message": "Updated via client",
    "hash": "...",
    "content": "def GET(request):\n    return {\"status\": \"ok\"}\n"
  }
}
```

## Rollback

```http
POST /objects/{object_id}
Content-Type: application/json
Authorization: Token <token>
```

Request:

```json
{
  "action": "rollback",
  "version_id": 1,
  "author": "api",
  "message": "Rollback to version 1"
}
```

Response:

```json
{
  "status": "ok",
  "message": "Rolled back to version 1",
  "version_id": 1,
  "new_version_id": 3,
  "object_id": "u_42_deals"
}
```

Rollback is non-destructive. The server should create a new latest version from
the old source, write that source to the object file, and preserve history.

The historical response reports the requested rollback version in `version_id`.
Future responses may add `new_version_id`, but must not remove `version_id`
without a client migration.

The current public server supports `new_version_id` and uses the same temporary
source-write gate as source updates:

```bash
DBBASIC_ENABLE_SOURCE_WRITES=true
DBBASIC_ADMIN_TOKEN=replace-with-a-local-dev-token
```

The token value shown here is a placeholder. Real deployments must generate a
server-specific secret outside the source tree. Production code should replace
that temporary gate with the real auth and permission system before rollback is
exposed to users.

## Destroy Object

```http
DELETE /objects/{object_id}?destroy=true
Authorization: Token <token>
```

Response:

```json
{
  "status": "ok",
  "message": "Object destroyed: u_42_deals",
  "object_id": "u_42_deals"
}
```

Destructive delete must be authenticated and authorization-checked.

`?destroy=true` never executes the object, even one that defines its own
`DELETE` method. It uses the same gates as `PUT /objects/{id}?source=true`
(`DBBASIC_ENABLE_SOURCE_WRITES`, the admin token, and the `source` permission
check): 401 unauthenticated, 403 when disabled or not allowed, 404 for an
unknown object. Destroy removes the source file only: the current source is
saved as a final version first if no version holds it, so versions, state and
logs are kept and the object can be restored from history or recreated. The
methods the object scheduled for itself with `_schedule` are unscheduled
(`unscheduled` in the response is how many). The
response also carries `version_id` and `correlation_id`, and a `source_destroy`
entry is written to the source change log. Any `destroy` value other than
`true` leaves `DELETE` as an ordinary execution of the object's `DELETE` method.

## Routing Compatibility

The historical server supports explicit station routing:

```http
GET /objects/{object_id}@{station_id}
```

The public v1 server does not need to promise distributed correctness, but code
should not accidentally treat `@` routing as a normal object ID. If station
routing is disabled, return a clear error instead of executing the wrong object.

## Compatibility Rules

- Keep `/objects` and `/objects/{object_id}` as the main HTTP surface.
- Keep query flags such as `source=true`, `state=true`, and `versions=true`.
- Keep `PUT /objects/{object_id}?source=true` for source updates.
- Keep rollback as `POST /objects/{object_id}` with `action=rollback`.
- Keep top-level fields existing clients read: `status`, `error`, `object_id`,
  `objects`, `source`, `state`, `metadata`, `logs`, `versions`, `version`,
  `version_id`, `message`, and `count`.
- Add fields only when old clients can ignore them safely.
- Do not require clients to move to a new path such as `/api/v1` without a
  compatibility layer.
