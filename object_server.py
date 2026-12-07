"""Minimal ASGI app for DBBASIC Object Server.

This is the first public server slice. Source writes are disabled by default
while the production auth and mutation paths are extracted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import contextlib
import base64
import binascii
import hashlib
import hmac
import contextvars
import ipaddress
import html
import json
import mimetypes
import logging
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

import http_api_contract
import object_access
import object_activity
import object_backup
import object_analytics
import object_api_keys
import object_device_tokens
import object_signup
import object_setup
import object_webdav
import object_collections
import object_correlation
import object_credentials
import object_daemon_control
import object_daemon_status
import object_events
import object_execution
import object_field_permissions
import object_file_changes
import object_files
import object_handlers
import object_identity
import object_identity_sources
import object_ids
import object_logs
import object_mcp
import object_metadata
import object_metrics_history
import object_multipart
import object_ops_log
import object_package_changes
import object_permission_audit
import object_permission_store
import object_permission_status
import object_permissions
import object_permission_why
import object_policy_diff
import object_packages
import object_rate_limit
import object_reader
import object_reconciles
import object_record_changes
import object_finance
import object_records
import object_data_dir_fs
import object_replication
import object_replication_journal
import object_replication_keys
import object_schema_versions
import object_stock
import object_ai
import object_backup_index
import object_backup_schedule
import object_realtime
import object_schemas
import object_search
import object_secret_mentions
import object_service_keys
import object_stt
import object_tts
import object_user_files
import object_site_routes
import object_source
import object_source_changes
import object_state
import object_versions
import object_worker_pool
import object_sandbox
import object_schedule
import object_namespace
import object_user_access
import object_user_shares
from object_namespace import (
    get_base_object_roots,
    get_object_roots,
    get_override_root,
    iter_object_sources,
    parse_user_object_id,
    resolve_object_id,
    validate_object_id,
)
from object_versions import InvalidObjectIdError
from python_object_runtime import MethodNotSupportedError, PythonObjectRuntime

SOURCE_WRITES_ENV = "DBBASIC_ENABLE_SOURCE_WRITES"
# Non-admin users writing source into their own u_<id>_ namespace. Separate
# from SOURCE_WRITES_ENV (the operator's switch) on purpose: user code is
# untrusted code. Refused anyway where user objects can't run sandboxed --
# see _user_code_isolation_error.
USER_SOURCE_WRITES_ENV = "DBBASIC_ENABLE_USER_SOURCE_WRITES"
# An owner sharing their u_<id>_ objects with other users, by user id
# (docs/user-object-sharing.md). Off: no share is written and none is
# honoured, so every route answers exactly as it did before sharing existed.
USER_OBJECT_SHARING_ENV = "DBBASIC_ENABLE_USER_OBJECT_SHARING"
FILE_WRITES_ENV = "DBBASIC_ENABLE_FILE_WRITES"
ADMIN_TOKEN_ENV = "DBBASIC_ADMIN_TOKEN"
DATA_DIR_ENV = "DBBASIC_DATA_DIR"
MAX_REQUEST_BYTES_ENV = "DBBASIC_MAX_REQUEST_BYTES"
MAX_OBJECT_FILE_BYTES_ENV = "DBBASIC_MAX_OBJECT_FILE_BYTES"
MAX_CONCURRENT_REQUESTS_ENV = "DBBASIC_MAX_CONCURRENT_REQUESTS"
MAX_CONCURRENT_EXECUTIONS_ENV = "DBBASIC_MAX_CONCURRENT_EXECUTIONS"
MAX_CONCURRENT_EXECUTIONS_PER_USER_ENV = "DBBASIC_MAX_CONCURRENT_EXECUTIONS_PER_USER"
RATE_LIMIT_REQUESTS_ENV = "DBBASIC_RATE_LIMIT_REQUESTS"
RATE_LIMIT_WINDOW_SECONDS_ENV = "DBBASIC_RATE_LIMIT_WINDOW_SECONDS"
RATE_LIMIT_TRUST_PROXY_HEADERS_ENV = "DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS"
# How many trusted proxies stand in front of the server, each appending the
# address it saw to X-Forwarded-For. 1 (Caddy alone) takes the rightmost entry.
TRUSTED_PROXY_HOPS_ENV = "DBBASIC_TRUSTED_PROXY_HOPS"
OBJECT_TIMEOUT_SECONDS_ENV = "DBBASIC_OBJECT_TIMEOUT_SECONDS"
TRUSTED_IN_PROCESS_OBJECTS_ENV = "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS"
PERMISSION_ENFORCEMENT_ENV = object_access.PERMISSION_ENFORCEMENT_ENV
PERMISSION_UNREADY_ENFORCEMENT_ENV = "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT"
# Explicit "yes, start even though the enforcement I asked for is blocked".
ALLOW_BLOCKED_ENFORCEMENT_START_ENV = "DBBASIC_ALLOW_START_WITH_BLOCKED_ENFORCEMENT"
# A hosted, multi-user box sets this so it can never come up with enforcement off.
REQUIRE_PERMISSION_ENFORCEMENT_ENV = "DBBASIC_REQUIRE_PERMISSION_ENFORCEMENT"
PERMISSION_AUDIT_ENV = "DBBASIC_ENABLE_PERMISSION_AUDIT"
PERMISSION_TRUST_HEADERS_ENV = "DBBASIC_PERMISSION_TRUST_HEADERS"
REQUIRE_KNOWN_IDENTITY_USERS_ENV = "DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS"
SESSION_LOGIN_ENV = "DBBASIC_ENABLE_SESSION_LOGIN"
SESSION_LOGIN_TOKEN_ENV = "DBBASIC_SESSION_LOGIN_TOKEN"
SESSION_ADMIN_GATES_ENV = "DBBASIC_ENABLE_SESSION_ADMIN_GATES"
PASSWORD_LOGIN_ENV = "DBBASIC_ENABLE_PASSWORD_LOGIN"
PASSWORD_LOGIN_FAILURE_DELAY_SECONDS = 0.5
LOGIN_LOCKOUT_ATTEMPTS_ENV = "DBBASIC_LOGIN_LOCKOUT_ATTEMPTS"
LOGIN_LOCKOUT_WINDOW_SECONDS_ENV = "DBBASIC_LOGIN_LOCKOUT_WINDOW_SECONDS"
DEFAULT_LOGIN_LOCKOUT_ATTEMPTS = 5
DEFAULT_LOGIN_LOCKOUT_WINDOW_SECONDS = 900
LOGIN_LOCKED_MESSAGE = "Too many failed attempts. Try again later."
# Failed device-token (ddt_) attempts per client address before every ddt_
# request from it is answered 429 until the window has passed (docs/device-tokens.md).
DEVICE_TOKEN_FAILURE_LIMIT_ENV = "DBBASIC_DEVICE_TOKEN_FAILURE_LIMIT"
DEVICE_TOKEN_FAILURE_WINDOW_SECONDS_ENV = "DBBASIC_DEVICE_TOKEN_FAILURE_WINDOW_SECONDS"
DEFAULT_DEVICE_TOKEN_FAILURE_LIMIT = 20
DEFAULT_DEVICE_TOKEN_FAILURE_WINDOW_SECONDS = 900
# Active device-token names one user may hold (the admin gate is exempt).
DEVICE_TOKENS_PER_USER_ENV = "DBBASIC_DEVICE_TOKENS_PER_USER"
DEFAULT_DEVICE_TOKENS_PER_USER = 100
# Until app-dns decides who owns a device name, only the admin gate issues
# device tokens. "true" brings back first-issuer ownership for signed-in users
# (any signed-in user may then claim a free name, and can tell taken from free).
DEVICE_TOKENS_USER_ISSUE_ENV = "DBBASIC_DEVICE_TOKENS_USER_ISSUE"
# "dns_names": the DNS app's dns_names collection decides who may manage a
# device name and whether a device token still authenticates
# (docs/device-tokens.md "Name ownership from dns_names"). Off by default.
DEVICE_NAME_OWNERSHIP_ENV = "DBBASIC_DEVICE_NAME_OWNERSHIP"
DEVICE_NAME_OWNERSHIP_DNS_NAMES = "dns_names"
_DEVICE_NAME_OWNERSHIP_OFF = {"", "off", "none", "false", "0", "no"}
# Without this, a startup sweep that would revoke more than half of the active
# tokens, or any while dns_names has no rows at all, revokes nothing and logs
# `device_token_sweep_held`: that shape is a damaged or restored collection far
# more often than a real clean-up, and a revoke cannot be undone.
DEVICE_NAME_SWEEP_FORCE_ENV = "DBBASIC_DEVICE_NAME_SWEEP_FORCE"
DNS_NAMES_COLLECTION = "dns_names"
DNS_NAMES_UNREADABLE_EVENT = "dns_names_unreadable"
DNS_NAMES_UNREADABLE_LOG_SECONDS = 60.0
_DNS_NAMES_UNREADABLE_LOGGED: dict[str, float] = {}
LANDING_PATH_ENV = "DBBASIC_AUTH_LANDING_PATH"
SIGNUP_ATTEMPTS_PER_HOUR_PER_IP = 5
RESET_ATTEMPTS_PER_HOUR_PER_IP = 10
# A wrong setup code is a guess at 100 bits, so these only keep the form from being a free hash oracle.
SETUP_ATTEMPTS_PER_HOUR_PER_IP = 10
SETUP_ATTEMPTS_PER_HOUR = 100
EMAILS_PER_HOUR_PER_ADDRESS = 3
SESSION_COOKIE_NAME = "dbbasic_session"
COOKIE_SECURE_ENV = "DBBASIC_COOKIE_SECURE"
SITE_ROUTES_ENV = "DBBASIC_ENABLE_SITE_ROUTES"
METRICS_SNAPSHOT_SECONDS_ENV = "DBBASIC_METRICS_SNAPSHOT_SECONDS"
DEFAULT_METRICS_SNAPSHOT_SECONDS = 60
RECORD_EVENTS_ENV = "DBBASIC_ENABLE_RECORD_EVENTS"
EVENT_KEEP_COUNT_ENV = "DBBASIC_EVENT_KEEP_COUNT"
EVENT_KEEP_SECONDS_ENV = "DBBASIC_EVENT_KEEP_SECONDS"
# 58's <block>_enabled kill switch, default ON: field-filter query params are
# read and applied unless explicitly disabled. Off degrades to "ignore the
# filter params" (unfiltered, same as before this feature), never to a 400 --
# see _handle_collection_records_get and 58's Degradation section.
FILTERING_ENABLED_ENV = "DBBASIC_ENABLE_FILTERING"
# 63 optimistic concurrency: gates whether an update's If-Match/expected_rev
# precondition is honored. Default on; flipping it off makes writes carrying
# a precondition behave as last-write-wins rather than turning a working
# write path into an error path under brownout (same posture as filtering).
CONCURRENCY_ENABLED_ENV = "DBBASIC_ENABLE_CONCURRENCY"
# 64 (feed): the <block>_enabled kill switch for GET /api/feed and the
# get_feed MCP verb. Default on; off degrades to an empty, non-error
# response (spec's Degradation section) -- `follows` itself, and the
# follow button, are untouched by this flag, only the composed read is.
FEED_ENABLED_ENV = "DBBASIC_ENABLE_FEED"
# Row-filter pushdown: off | shadow | on, default OFF. With enforcement on,
# a permission-filtered list runs the engine on every row of the collection;
# `on` runs it only on the rows object_permissions.plan_row_filter says could
# be allowed, found through a per-field index (object_records). `shadow`
# computes both, serves the full scan, and records any difference in the ops
# log. See _read_records_for_row_filter and docs/permissions-model.md.
ROW_FILTER_INDEX_ENV = "DBBASIC_ROW_FILTER_INDEX"
ROW_FILTER_INDEX_OFF = "off"
ROW_FILTER_INDEX_SHADOW = "shadow"
ROW_FILTER_INDEX_ON = "on"
# Bounds on what shadow mode may write to the ops log, per process: one row
# per collection per interval, and a lifetime cap. The ops log is capped at
# 5000 rows already, but the login lockout counts failures out of that same
# window, so "bounded" is not enough -- a planner that is wrong on every
# request must not be able to evict login failures. 200 rows a process is
# plenty of evidence that the index disagrees; the counters keep counting.
ROW_FILTER_SHADOW_MIN_INTERVAL_SECONDS = 60.0
ROW_FILTER_SHADOW_MAX_EVENTS = 200
ROW_FILTER_SHADOW_MAX_IDS = 5
# Query params the collection-records GET route reserves for pagination/
# sort/search rather than treating as a field filter (58's Encoding
# section); every other param is a `field` or `field.op` filter condition.
FILTER_RESERVED_PARAMS = frozenset({"limit", "offset", "sort", "q"})
# `field.in=a,b,c,...` cap (58's Open Questions: bound the list so `in`
# can't become an unbounded OR by the back door).
FILTER_IN_MAX_VALUES = 50
PACKAGES_DIR_ENV = "DBBASIC_PACKAGES_DIR"
PRIVATE_PACKAGES_DIR_ENV = "DBBASIC_PRIVATE_PACKAGES_DIR"
DEFAULT_PRIVATE_PACKAGES_DIR = "packages-private"
PACKAGE_INSTALLS_ENABLED_ENV = "DBBASIC_ENABLE_PACKAGE_INSTALLS"
PACKAGE_RESTORE_ENABLED_ENV = "DBBASIC_ENABLE_PACKAGE_RESTORE"
DEFAULT_MAX_REQUEST_BYTES = 1_048_576
DEFAULT_MAX_OBJECT_FILE_BYTES = DEFAULT_MAX_REQUEST_BYTES
DEFAULT_MAX_CONCURRENT_REQUESTS = 64
DEFAULT_MAX_CONCURRENT_EXECUTIONS = 8
# 3 of the default 8: three users can saturate the pool, one cannot. A single
# customer rarely needs more than a few overlapping requests to their own code.
DEFAULT_MAX_CONCURRENT_EXECUTIONS_PER_USER = 3
USER_EXECUTION_RETRY_AFTER_SECONDS = 1
DEFAULT_RATE_LIMIT_REQUESTS = 0
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60
DEFAULT_OBJECT_TIMEOUT_SECONDS = 0.0
# ?logs=true&offset= bound. Retention keeps at most a few million entries
# (33 files of 10 MB), so this only refuses numbers no log can reach.
LOG_OFFSET_MAX = 10_000_000
TRUE_VALUES = {"1", "true", "yes", "on"}
SENSITIVE_GET_FLAGS = {
    "source",
    "source_changes",
    "changes",
    "state",
    "logs",
    "metadata",
    "versions",
    "files",
    "file",
    "schedules",
}
RECORD_EVENT_TYPES = {
    "create": "collection.record.created",
    "update": "collection.record.updated",
    "delete": "collection.record.deleted",
}
ADMIN_CHANGE_KINDS = frozenset({"source", "file", "record", "package"})

REALTIME_ENABLED_ENV = "DBBASIC_ENABLE_REALTIME"
REALTIME_QUEUE_MAX_ENV = "DBBASIC_REALTIME_QUEUE_MAX"
WEBSOCKET_PATH = "/ws"
MAX_WS_SUBSCRIPTIONS = 64
_realtime_hub = object_realtime.RealtimeHub()

_runtime = PythonObjectRuntime()


class RequestMetrics:
    """Thread-safe, in-process request metrics for health and Scroll."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start_time = time.time()
        self._total_requests = 0
        self._total_errors = 0
        self._total_4xx = 0
        self._response_times_ms: deque[float] = deque(maxlen=1000)
        self._methods: Counter[str] = Counter()
        self._status_codes: Counter[int] = Counter()
        self._paths: Counter[str] = Counter()
        self._path_errors: Counter[str] = Counter()
        self._recent_errors: deque[dict[str, Any]] = deque(maxlen=50)

    def record_request(self, method: str, path: str, status: int, duration_ms: float) -> None:
        with self._lock:
            self._total_requests += 1
            self._methods[method] += 1
            self._status_codes[status] += 1
            self._paths[path] += 1
            self._response_times_ms.append(duration_ms)

            if status >= 500:
                self._total_errors += 1
                self._path_errors[path] += 1
            if 400 <= status < 500:
                self._total_4xx += 1
                self._path_errors[path] += 1
            if status >= 400:
                self._recent_errors.append(
                    {
                        "timestamp": _utc_timestamp(),
                        "method": method,
                        "path": path,
                        "status": status,
                        "duration_ms": round(duration_ms, 2),
                    }
                )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            uptime_seconds = max(time.time() - self._start_time, 0.001)
            response_times = list(self._response_times_ms)
            total_requests = self._total_requests
            total_errors = self._total_errors
            total_4xx = self._total_4xx
            methods = dict(self._methods)
            status_codes = {str(code): count for code, count in self._status_codes.items()}
            top_paths = [
                {
                    "path": path,
                    "requests": count,
                    "errors": self._path_errors.get(path, 0),
                }
                for path, count in self._paths.most_common(10)
            ]
            recent_errors = list(self._recent_errors)

        return {
            "uptime_seconds": round(uptime_seconds, 3),
            "uptime_human": _human_duration(uptime_seconds),
            "total_requests": total_requests,
            "total_errors": total_errors,
            "total_4xx": total_4xx,
            "requests_per_second": round(total_requests / uptime_seconds, 2),
            "error_rate": round((total_errors / total_requests * 100) if total_requests else 0, 2),
            "response_time_ms": _response_time_summary(response_times),
            "methods": methods,
            "status_codes": status_codes,
            "top_paths": top_paths,
            "recent_errors": recent_errors,
        }


class RequestBodyTooLargeError(ValueError):
    """Raised when an inbound HTTP request body exceeds the configured cap."""

    def __init__(self, *, max_bytes: int, actual_bytes: int):
        self.max_bytes = max_bytes
        self.actual_bytes = actual_bytes
        super().__init__("Request body too large")


class ConcurrencyToken:
    """Release handle for a claimed concurrency slot."""

    def __init__(self, limiter: "ConcurrencyLimiter | None"):
        self._limiter = limiter
        self._released = False

    def release(self) -> None:
        if self._released:
            return

        self._released = True
        if self._limiter is not None:
            self._limiter.release()


class ConcurrencyLimiter:
    """Small per-process non-queueing concurrency limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight = 0

    def try_acquire(self, limit: int) -> ConcurrencyToken | None:
        if limit <= 0:
            return ConcurrencyToken(None)

        with self._lock:
            if self._in_flight >= limit:
                return None
            self._in_flight += 1

        return ConcurrencyToken(self)

    def release(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    def snapshot(self, limit: int) -> dict[str, Any]:
        with self._lock:
            in_flight = self._in_flight

        if limit <= 0:
            return {
                "in_flight": in_flight,
                "max": limit,
                "available": None,
                "limited": False,
            }

        return {
            "in_flight": in_flight,
            "max": limit,
            "available": max(limit - in_flight, 0),
            "limited": True,
        }


class KeyedConcurrencyLimiter:
    """Per-key (per-user) non-queueing concurrency cap.

    The global execution cap is a shared pool: one customer's slow requests
    could fill all of it and every other customer got "Server is busy". This
    caps what one user may hold, so the pool is only ever exhausted by many
    users, not by one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: dict[str, int] = {}

    def try_acquire(self, key: str, limit: int) -> "KeyedToken | None":
        if limit <= 0:
            return KeyedToken(None, key)
        with self._lock:
            if self._in_flight.get(key, 0) >= limit:
                return None
            self._in_flight[key] = self._in_flight.get(key, 0) + 1
        return KeyedToken(self, key)

    def release(self, key: str) -> None:
        with self._lock:
            count = self._in_flight.get(key, 0) - 1
            if count > 0:
                self._in_flight[key] = count
            else:
                self._in_flight.pop(key, None)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._in_flight)


class KeyedToken:
    def __init__(self, limiter: KeyedConcurrencyLimiter | None, key: str) -> None:
        self._limiter = limiter
        self._key = key
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._limiter is not None:
            self._limiter.release(self._key)


_request_limiter = ConcurrencyLimiter()
_execution_limiter = ConcurrencyLimiter()
_user_execution_limiter = KeyedConcurrencyLimiter()
_LOG = logging.getLogger("dbbasic.object_server")
_metrics = RequestMetrics()

_worker_pool: object_worker_pool.WorkerPool | None = None
_worker_pool_size_used: int = 0
_worker_pool_lock = asyncio.Lock()


async def app(scope: dict[str, Any], receive, send) -> None:
    """ASGI application entry point."""
    if scope["type"] == "lifespan":
        await _handle_lifespan(receive, send)
        return

    if scope["type"] == "websocket":
        await _handle_websocket(scope, receive, send)
        return

    if scope["type"] != "http":
        return

    method = scope.get("method", "GET").upper()
    path = scope.get("path", "/")
    status_code = 500
    started_at = time.perf_counter()
    request_headers = _parse_headers(scope.get("headers", []))
    correlation_id = object_correlation.ensure_correlation_id(
        request_headers.get(object_correlation.CORRELATION_ID_HEADER)
    )
    correlation_token = object_correlation.set_current_correlation_id(correlation_id)
    # The caller's address, decided once: objects read it as _client_ip.
    client_ip_token = _REQUEST_CLIENT_IP.set(_client_ip(scope, request_headers))
    device_token_ctx = _REQUEST_DEVICE.set(None)
    replication_key_ctx = _REQUEST_REPLICATION_KEY.set(None)
    # Why this request changes what it changes, when the caller says
    # (object_record_changes: the history records it as the entry message).
    reason_token = object_record_changes.set_change_reason(
        request_headers.get(object_record_changes.CHANGE_REASON_HEADER))
    minted_visitor_token = _mint_visitor_token(path, request_headers)

    response_started = False

    async def send_with_metrics(message):
        nonlocal status_code, response_started
        if message["type"] == "http.response.start":
            response_started = True
            status_code = int(message.get("status", status_code))
            headers = list(message.get("headers", []))
            if not any(
                name.lower() == object_correlation.CORRELATION_ID_HEADER.encode("latin-1")
                for name, _value in headers
            ):
                headers.append(
                    (
                        object_correlation.CORRELATION_ID_HEADER.encode("latin-1"),
                        correlation_id.encode("latin-1"),
                    )
                )
            if minted_visitor_token:
                headers.append((
                    b"set-cookie",
                    object_analytics.visitor_cookie_header(
                        minted_visitor_token,
                        secure=_cookie_secure_enabled(),
                    ).encode("latin-1"),
                ))
            message = {**message, "headers": headers}
        await send(message)

    try:
        try:
            await _handle_http(scope, receive, send_with_metrics)
        except IdentityStoreUnavailable:
            if response_started:
                raise
            await _send_identity_store_unavailable(send_with_metrics)
        except AccountUnusable:
            if response_started:
                raise
            await _send_account_unusable(send_with_metrics)
        except DeviceTokenRefused as exc:
            if response_started:
                raise
            await _send_device_token_refused(send_with_metrics, exc)
        except ReplicationKeyRefused as exc:
            if response_started:
                raise
            await _send_replication_key_refused(send_with_metrics, exc)
        except object_replication_journal.NotPrimaryError as exc:
            # A write to a collection this box follows (or a write on a box
            # that is not the primary), from any route that let it through:
            # 409 naming the primary, never a 500.
            if response_started:
                raise
            await _send_json(send_with_metrics, _not_primary_refusal(exc)[1], status=409)
    finally:
        object_record_changes.reset_change_reason(reason_token)
        object_correlation.reset_current_correlation_id(correlation_token)
        _REQUEST_CLIENT_IP.reset(client_ip_token)
        _REQUEST_DEVICE.reset(device_token_ctx)
        _REQUEST_REPLICATION_KEY.reset(replication_key_ctx)
        duration_ms = (time.perf_counter() - started_at) * 1000
        _metrics.record_request(method, path, status_code, duration_ms)
        await _capture_page_view(scope, method, path, status_code, request_headers,
                                 minted_visitor_token=minted_visitor_token)


def _mint_visitor_token(path: str, headers: dict[str, str]) -> str:
    """A new anonymous visitor token for this response, or "" for none.

    Decided ONCE per request, before the response starts, because the same
    answer is needed in two places: the `set-cookie` header on the way out
    and the `page_views.session_id` stamp on the row that request writes.
    Minting it twice would give a visitor a cookie whose value never
    appears in the log.

    Every refusal (analytics off, DNT, Sec-GPC, an existing cookie, a
    non-page path) lives in object_analytics.should_set_visitor_cookie,
    which is pure and tested; this function is the wiring and nothing
    else. Best-effort like the rest of the analytics path: a visitor
    counter may never be the reason a response fails.
    """
    try:
        if not object_analytics.should_set_visitor_cookie(path, headers):
            return ""
        return object_analytics.new_visitor_token()
    except Exception:  # noqa: BLE001 -- analytics must never break a response
        return ""


async def _capture_page_view(
    scope: dict[str, Any], method: str, path: str, status_code: int,
    headers: dict[str, str], *, minted_visitor_token: str = "",
) -> None:
    """Append one page_views row for this request (analytics). Off unless
    DBBASIC_ANALYTICS is set; skips asset/infra paths; the file write is
    offloaded to a thread so it never blocks the event loop under load; and the
    whole thing is best-effort -- analytics must NEVER break a response (a
    missing page_views collection, a full disk, anything, is swallowed)."""
    try:
        if not object_analytics.analytics_enabled() or not object_analytics.should_capture(path):
            return
        record = object_analytics.build_page_view(
            path=path, method=method, status=status_code,
            ip=_client_ip(scope, headers), headers=headers,
            owners=object_analytics.owner_ips(),
            # The operator's own automation is not visitor traffic. This is a
            # constant-time env compare, not an auth lookup -- the hot path
            # stays cheap, and a signed-in member browsing is deliberately
            # still counted as the real traffic it is.
            is_operator=_request_is_operator(headers),
            # The cookie this response is setting. The browser cannot have
            # sent it back yet, so without it the first page of every visit
            # is threadless and every funnel starts one step late.
            minted_visitor_token=minted_visitor_token,
        )
        base_dir = _data_dir()

        def _write() -> None:
            try:
                # write-path: server-authored analytics row, no caller values written
                object_records.create_collection_record(
                    object_analytics.PAGE_VIEWS_COLLECTION, record,
                    base_dir=base_dir, actor="server:analytics",
                )
            except Exception:  # noqa: BLE001 -- never surface an analytics write error
                pass

        await asyncio.to_thread(_write)
    except Exception:  # noqa: BLE001 -- belt and suspenders on the hot path
        pass


def _secret_equals(given: str, secret: str) -> bool:
    """Constant-time comparison of a presented credential with a configured one.

    On bytes: hmac.compare_digest refuses a str with non-ASCII characters
    (TypeError), so a header like "Bearer \u00e9" answered 500 instead of
    being an ordinary wrong token.
    """
    return hmac.compare_digest(given.encode("utf-8"), secret.encode("utf-8"))


def _request_is_operator(headers: dict[str, str]) -> bool:
    """True when this request carried the admin token.

    Deliberately only the token, and deliberately constant-time: this runs
    on every request, so it may not touch disk, and it must not leak the
    token through timing. A session cookie is NOT resolved here -- that
    would be a per-request identity lookup on the hot path, and a signed-in
    member is traffic worth measuring anyway.
    """
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if not admin_token:
        return False
    request_token = _authorization_token(headers)
    if not request_token:
        return False
    return _secret_equals(request_token, admin_token)


def _realtime_enabled() -> bool:
    value = os.environ.get(REALTIME_ENABLED_ENV)
    if value is None:
        return True
    return value.strip().lower() in TRUE_VALUES


def _realtime_queue_max() -> int:
    return _env_int(REALTIME_QUEUE_MAX_ENV, object_realtime.DEFAULT_QUEUE_MAX)


async def _handle_websocket(scope: dict[str, Any], receive, send) -> None:
    """_handle_websocket_connection with the caller's address set, as app()
    sets it for HTTP: the device-token failure limit counts per address."""
    client_ip_token = _REQUEST_CLIENT_IP.set(
        _client_ip(scope, _parse_headers(scope.get("headers", [])))
    )
    device_token_ctx = _REQUEST_DEVICE.set(None)
    try:
        await _handle_websocket_connection(scope, receive, send)
    finally:
        _REQUEST_DEVICE.reset(device_token_ctx)
        _REQUEST_CLIENT_IP.reset(client_ip_token)


async def _handle_websocket_connection(scope: dict[str, Any], receive, send) -> None:
    """Live push transport: authenticated, permission-filtered record events.

    A client connects to /ws with its session (cookie or bearer),
    subscribes to collections it is allowed to read, and receives a small
    signal ({type: record, collection, record_id, action}) whenever a
    matching record it can see changes — never the record body, so no
    surface can leak fields. The client refetches through the normal
    permission-enforced API. The durable event log stays as the poll-based
    fallback for missed events and multi-worker deployments.
    """
    headers = _parse_headers(scope.get("headers", []))

    # Consume the connect frame first so we can accept or reject cleanly.
    connect = await receive()
    if connect.get("type") != "websocket.connect":
        return

    if not _realtime_enabled() or scope.get("path") != WEBSOCKET_PATH:
        await send({"type": "websocket.close", "code": 1008})
        return

    try:
        # A replication key (drk_) opens no socket: refused like a bad device
        # token, counted against the address.
        _replication_key_entry_check(headers, WEBSOCKET_PATH)
        if _device_token_entry_check(headers) is not None:
            # Checked (and counted against the address's failure limit) like
            # any ddt_ request, then refused: a device has anonymous rights,
            # and anonymous callers get no live push.
            await send({"type": "websocket.close", "code": 1008})
            return
        subject = _permission_subject(headers)
    except IdentityStoreUnavailable:
        await send({"type": "websocket.close", "code": 1013})  # try again later
        return
    except (AccountUnusable, DeviceTokenRefused, ReplicationKeyRefused):
        await send({"type": "websocket.close", "code": 1008})
        return
    if subject.user_id is None and "admin" not in subject.roles:
        await send({"type": "websocket.close", "code": 1008})
        return

    await send({"type": "websocket.accept"})
    queue: "asyncio.Queue[dict[str, Any]]" = asyncio.Queue(maxsize=_realtime_queue_max())
    subscriber = object_realtime.Subscriber(subject=subject, queue=queue)
    _realtime_hub.add(subscriber)
    await _ws_send(send, {"type": "welcome", "user": subject.user_id})

    reader = asyncio.ensure_future(_ws_reader(receive, send, subscriber))
    writer = asyncio.ensure_future(_ws_writer(send, queue))
    try:
        done, pending = await asyncio.wait(
            {reader, writer}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        for task in done:
            with contextlib.suppress(Exception):
                task.result()
    finally:
        _realtime_hub.remove(subscriber)
        with contextlib.suppress(Exception):
            await send({"type": "websocket.close"})


async def _ws_reader(receive, send, subscriber) -> None:
    while True:
        message = await receive()
        kind = message.get("type")
        if kind == "websocket.disconnect":
            return
        if kind != "websocket.receive":
            continue
        text = message.get("text")
        if not text:
            continue
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        action = data.get("action")
        if action == "subscribe":
            for collection in _ws_clean_collections(data.get("collections")):
                if len(subscriber.collections) >= MAX_WS_SUBSCRIPTIONS:
                    break
                if _ws_can_subscribe(subscriber.subject, collection):
                    subscriber.collections.add(collection)
            await _ws_send(
                send, {"type": "subscribed", "collections": sorted(subscriber.collections)}
            )
        elif action == "unsubscribe":
            for collection in _ws_clean_collections(data.get("collections")):
                subscriber.collections.discard(collection)
            await _ws_send(
                send, {"type": "subscribed", "collections": sorted(subscriber.collections)}
            )
        elif action == "ping":
            await _ws_send(send, {"type": "pong"})


async def _ws_writer(send, queue) -> None:
    while True:
        event = await queue.get()
        await _ws_send(send, event)


async def _ws_send(send, payload: dict[str, Any]) -> None:
    await send({"type": "websocket.send", "text": json.dumps(payload, default=str)})


def _ws_clean_collections(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and object_collections.validate_collection_name(item):
            out.append(item)
        if len(out) >= MAX_WS_SUBSCRIPTIONS:
            break
    return out


def _ws_can_subscribe(subject, collection: str) -> bool:
    """A subject may follow a collection only if it may read it."""
    if not _permission_checks_enabled() or not _permission_enforcement_enabled():
        return True
    try:
        policy = object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError):
        return False
    decision = object_permissions.check_permission(
        subject, object_permissions.READ, policy=policy, collection=collection
    )
    return decision.allowed


def _realtime_publish(collection: str, record_id: str, action: str, record) -> None:
    """Push a record-change signal to permitted live subscribers.

    Runs the same read decision as a GET: with enforcement on, a
    subscriber only hears about a record its row filter would let it see.
    Only the id and action travel — never the record body.
    """
    if not _realtime_enabled() or not collection:
        return
    subscribers = _realtime_hub.wanting(collection)
    if not subscribers:
        return

    enforced = _permission_checks_enabled() and _permission_enforcement_enabled()
    policy = None
    if enforced:
        try:
            policy = object_permission_store.load_policy(_data_dir())
        except (OSError, ValueError):
            return  # cannot filter safely -> do not push

    event = {
        "type": "record",
        "collection": collection,
        "record_id": record_id,
        "action": action,
    }
    for subscriber in subscribers:
        if enforced and record is not None:
            decision = object_permissions.check_permission(
                subscriber.subject,
                object_permissions.READ,
                policy=policy,
                collection=collection,
                record=record,
            )
            if not decision.allowed:
                continue
        subscriber.deliver(dict(event))


async def _handle_http(scope: dict[str, Any], receive, send) -> None:
    method = scope.get("method", "GET").upper()
    path = scope.get("path", "/")
    query = _parse_query(scope.get("query_string", b""))
    raw_headers = scope.get("headers", [])
    headers = _parse_headers(raw_headers)
    correlation_id = object_correlation.current_correlation_id()
    if correlation_id is not None:
        headers[object_correlation.CORRELATION_ID_HEADER] = correlation_id

    # Two Authorization headers mean a proxy and this server could pick
    # different ones. Refuse rather than guess (the parsed dict keeps the last).
    if sum(1 for name, _ in raw_headers if name.lower() == b"authorization") > 1:
        await _send_json(
            send,
            {"status": "error", "error": "Multiple Authorization headers are not allowed"},
            status=400,
        )
        return

    # A device token (ddt_, Bearer or Basic password) is checked here, before
    # any route or object runs: unknown, revoked or malformed is 401, too
    # many failures from this address is 429 (app() answers both), never
    # anonymous. Every later identity lookup resolves it the same way.
    _device_token_entry_check(headers)
    # A replication key (drk_) is checked beside it, also before any route:
    # it is accepted on the /replication/ routes and nowhere else. On every
    # other path it is 401 whether or not the key is good, and it is never
    # anonymous, never a session, never sent to an identity source.
    _replication_key_entry_check(headers, path)

    _maybe_append_metrics_snapshot()
    _permission_readiness_watch()

    if path == "/health":
        if _is_detailed_health(query) and await _send_rate_limit_if_needed(scope, headers, send):
            return
        await _handle_health(send, query, headers)
        return

    if await _send_rate_limit_if_needed(scope, headers, send):
        return

    if not await _prewarm_identity_sources(headers):
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Identity verification is temporarily unavailable",
                "retry_after": IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS,
            },
            status=503,
            headers=[("retry-after", str(IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS))],
        )
        return

    # A one-click box with no owner yet answers nothing but /health and /setup (object_setup). The admin
    # token still works: whoever holds it already has root on the box.
    if (
        path != object_setup.SETUP_PATH
        and object_setup.waiting(_data_dir())
        and _admin_token_gate_error(headers, "") is not None
    ):
        await _send_setup_waiting(send, method, headers)
        return

    if (
        method not in {"GET", "HEAD", "OPTIONS"}
        and _authorization_token(headers) is None
        and _session_cookie_token(headers) is not None
        and not _cookie_request_origin_allowed(headers)
    ):
        await _send_json(
            send,
            {"status": "error", "error": "Cross-origin cookie request rejected"},
            status=403,
        )
        return

    request_limit = _max_concurrent_requests()
    request_token = _request_limiter.try_acquire(request_limit)
    if request_token is None:
        await _send_capacity_error(send, limit_name="requests", max_concurrent=request_limit)
        return

    try:
        try:
            body = await _read_body(
                receive, headers=headers, max_bytes=_webdav_body_limit(method, path)
            )
        except RequestBodyTooLargeError as exc:
            await _send_request_too_large(send, exc)
            return

        # Replication (off unless DBBASIC_ENABLE_REPLICATION): with it off
        # the routes do not exist and the path is routed as it always was.
        # First in the chain, and the ONLY place a request that was let in
        # with a replication key can go: no route added above or below can
        # ever be reached with one.
        if object_replication_journal.enabled() and path.startswith(
                http_api_contract.REPLICATION_PREFIX):
            await _handle_replication(
                send, method, path.removeprefix(http_api_contract.REPLICATION_PREFIX),
                query, headers)
            return
        if _REQUEST_REPLICATION_KEY.get() is not None:  # not reachable; fail closed
            raise ReplicationKeyRefused(401)

        if path == http_api_contract.MCP_PATH:
            await _handle_mcp(send, method, body, headers)
            return

        webhooks_prefix = http_api_contract.WEBHOOKS_PATH + "/"
        if path.startswith(webhooks_prefix):
            await _handle_webhook(send, method, path.removeprefix(webhooks_prefix),
                                  body, query, headers)
            return

        if path == http_api_contract.EXCHANGE_PROFILE_PATH:
            await _handle_exchange_profile(send, method, headers)
            return

        if path == http_api_contract.SEARCH_PATH:
            await _handle_search(send, method, query, headers)
            return

        if path == http_api_contract.AI_CHAT_PATH:
            await _handle_ai_chat(send, method, body, headers)
            return

        if path == http_api_contract.TTS_PATH:
            await _handle_tts(send, method, body, headers)
            return

        if path == http_api_contract.STT_PATH:
            await _handle_stt(send, method, body, headers)
            return

        if path == http_api_contract.READ_PATH:
            await _handle_read(send, method, body, headers)
            return

        schema_meta_prefix = f"{http_api_contract.SCHEMA_META_PATH}/"
        if path.startswith(schema_meta_prefix):
            await _handle_schema_meta(send, method, path.removeprefix(schema_meta_prefix))
            return

        if path == http_api_contract.FLAGS_PATH:
            await _handle_flags(send, method, headers)
            return

        if path == http_api_contract.ACTIVITY_PATH:
            await _handle_activity(send, method, query, headers)
            return

        # 64 (feed): the composed follow-graph read. Lives at /api/feed, not
        # bare /feed, because /feed is this feature's own PAGE route (site_feed,
        # packages/app-feed), resolved further down by the site-route
        # convention -- the same /api/{x} (data) vs /{x} (page) split
        # /api/activity above already uses opposite site_activity, so the two
        # surfaces never collide on one path.
        if path == "/api/feed":
            await _handle_feed(send, method, query, headers)
            return

        # Stage 7 derived-read verbs: folded/computed data an agent can't get
        # as a plain collection read. Owner-scoped (the caller's own books/
        # stock), thin wrappers over object_stock/object_finance's own pure
        # fold functions -- the MCP get_stock_levels/get_finance_summary verbs
        # route here.
        if path == "/api/stock":
            await _handle_stock_levels(send, method, headers)
            return
        if path == "/api/finance/summary":
            await _handle_finance_summary(send, method, headers)
            return

        if path == http_api_contract.PREFS_PATH:
            await _handle_prefs(send, method, headers)
            return

        prefs_prefix = http_api_contract.PREFS_PATH + "/"
        if path.startswith(prefs_prefix):
            await _handle_pref(send, method, path[len(prefs_prefix):], body, headers)
            return

        if path == http_api_contract.WEBDAV_PATH or path.startswith(http_api_contract.WEBDAV_PATH + "/"):
            await _handle_webdav(send, method, path, body, headers)
            return

        if path == http_api_contract.USER_FILES_PATH:
            await _handle_user_file_upload(send, method, body, headers)
            return

        user_file_prefix = http_api_contract.USER_FILES_PATH + "/"
        if path.startswith(user_file_prefix):
            await _handle_user_file(send, method, path[len(user_file_prefix):], headers)
            return

        if path == "/api/share":
            await _handle_share(send, method, query, body, headers)
            return
        if path.startswith("/api/share/"):
            await _handle_share_revoke(send, method, path[len("/api/share/"):], headers)
            return

        if path == http_api_contract.LOGIN_PATH:
            await _handle_login(send, method, query, body, headers)
            return

        if path == http_api_contract.LOGOUT_PATH:
            await _handle_logout(send, method, headers)
            return

        if path == http_api_contract.SIGNUP_PATH:
            await _handle_signup(scope, send, method, query, body, headers)
            return

        if path == object_setup.SETUP_PATH:
            await _handle_setup(scope, send, method, body, headers)
            return

        if path == http_api_contract.VERIFY_EMAIL_PATH:
            await _handle_verify_email(send, method, query, body, headers)
            return

        if path == http_api_contract.PASSWORD_RESET_PATH:
            await _handle_password_reset(scope, send, method, query, body, headers)
            return

        if path == http_api_contract.PASSWORD_RESET_CONFIRM_PATH:
            await _handle_password_reset_confirm(send, method, query, body, headers)
            return

        if path == http_api_contract.IDENTITY_ACCOUNTS_PATH:
            await _handle_identity_accounts(send, method, body, headers)
            return

        identity_account_prefix = http_api_contract.IDENTITY_ACCOUNTS_PATH + "/"
        if path.startswith(identity_account_prefix):
            account_id = path[len(identity_account_prefix):]
            await _handle_identity_account(send, method, account_id, headers, body)
            return

        if path == http_api_contract.IDENTITY_USERS_PATH:
            await _handle_identity_users(send, method, query, body, headers)
            return

        identity_user_prefix = http_api_contract.IDENTITY_USERS_PATH + "/"
        if path.startswith(identity_user_prefix):
            user_id = path[len(identity_user_prefix):]
            await _handle_identity_user(send, method, user_id, body, headers)
            return

        if path == http_api_contract.IDENTITY_SESSIONS_PATH:
            await _handle_identity_sessions(send, method, body, headers)
            return

        identity_session_prefix = http_api_contract.IDENTITY_SESSIONS_PATH + "/"
        if path.startswith(identity_session_prefix):
            session_id = path[len(identity_session_prefix):]
            await _handle_identity_session(send, method, session_id, headers)
            return

        if path == http_api_contract.IDENTITY_CURRENT_SESSION_PATH:
            await _handle_identity_current_session(send, method, body, headers)
            return

        if path == http_api_contract.IDENTITY_PATH:
            await _handle_identity(send, method, headers)
            return

        if path == http_api_contract.PERMISSIONS_POLICY_PATH:
            await _handle_permissions_policy(send, method, body, headers)
            return

        if path == http_api_contract.PERMISSIONS_STATUS_PATH:
            await _handle_permissions_status(send, method, headers)
            return

        if path == http_api_contract.PERMISSIONS_CHECK_PATH:
            await _handle_permissions_check(send, method, body, headers)
            return

        if path == http_api_contract.PERMISSIONS_AUDIT_PATH:
            await _handle_permissions_audit(send, method, query, headers)
            return

        if path == http_api_contract.PERMISSIONS_UNSHIPPED_PATH:
            await _handle_permissions_unshipped(send, method, headers)
            return

        if path == http_api_contract.PERMISSIONS_WHY_PATH:
            await _handle_permissions_why(send, method, body, headers)
            return

        if path == http_api_contract.EVENTS_PATH:
            await _handle_events(send, method, query, body, headers)
            return

        if path == http_api_contract.EVENT_DELIVERIES_PATH:
            await _handle_event_deliveries(send, method, query, headers)
            return

        if path == http_api_contract.EVENT_SUBSCRIPTIONS_PATH:
            await _handle_event_subscriptions(send, method, query, body, headers)
            return

        if path == http_api_contract.ADMIN_STATUS_PATH:
            await _handle_admin_status(send, method, headers)
            return

        if path == http_api_contract.ADMIN_STORAGE_PATH:
            await _handle_admin_storage(send, method, headers)
            return

        if path == http_api_contract.ADMIN_CHANGES_PATH:
            await _handle_admin_changes(send, method, query, headers)
            return

        if path == http_api_contract.ADMIN_OPS_PATH:
            await _handle_admin_ops(send, method, query, headers)
            return

        if path == http_api_contract.ADMIN_BACKUPS_PATH:
            await _handle_admin_backups(send, method, headers)
            return

        if path in (http_api_contract.ADMIN_SCHEDULED_BACKUPS_PATH,
                    http_api_contract.ADMIN_SCHEDULED_BACKUPS_RUN_PATH,
                    http_api_contract.ADMIN_SCHEDULED_BACKUPS_TEST_PATH):
            await _handle_admin_scheduled_backups(send, method, path, headers)
            return

        admin_backups_prefix = f"{http_api_contract.ADMIN_BACKUPS_PATH}/"
        if path.startswith(admin_backups_prefix):
            tail = path.removeprefix(admin_backups_prefix)
            if tail.endswith("/download"):
                backup_id = tail.removesuffix("/download")
                await _handle_admin_backup_download(send, method, backup_id, headers)
                return
            if tail.endswith("/preview"):
                backup_id = tail.removesuffix("/preview")
                await _handle_admin_backup_preview(send, method, backup_id, query, headers)
                return
            if tail.endswith("/record"):
                backup_id = tail.removesuffix("/record")
                await _handle_admin_backup_record(send, method, backup_id, query, headers)
                return
            await _send_json(send, {"status": "error", "error": "Not found"}, status=404)
            return

        if path == http_api_contract.ADMIN_FILES_PATH:
            await _handle_admin_files(send, method, query, headers)
            return

        admin_files_prefix = f"{http_api_contract.ADMIN_FILES_PATH}/"
        if path.startswith(admin_files_prefix):
            object_id = path.removeprefix(admin_files_prefix)
            await _handle_admin_object_files(send, method, object_id, query, body, headers)
            return

        if path == http_api_contract.ADMIN_RECONCILES_PATH:
            await _handle_admin_reconciles(send, method, query, headers)
            return

        admin_reconciles_prefix = f"{http_api_contract.ADMIN_RECONCILES_PATH}/"
        if path.startswith(admin_reconciles_prefix):
            reconcile_tail = path.removeprefix(admin_reconciles_prefix)
            if reconcile_tail.endswith("/resolve"):
                reconcile_id = reconcile_tail.removesuffix("/resolve")
                await _handle_admin_reconcile_resolve(send, method, reconcile_id, body, headers)
            else:
                await _handle_admin_reconcile(send, method, reconcile_tail, headers)
            return

        if path == http_api_contract.ADMIN_OBJECTS_PATH:
            await _handle_admin_objects(send, method, body, headers)
            return

        admin_objects_prefix = f"{http_api_contract.ADMIN_OBJECTS_PATH}/"
        if path.startswith(admin_objects_prefix):
            object_tail = path.removeprefix(admin_objects_prefix)
            if object_tail.endswith("/execute"):
                object_id = object_tail.removesuffix("/execute")
                await _handle_admin_object_execute(send, method, object_id, body, headers)
                return

            if object_tail.endswith("/override"):
                object_id = object_tail.removesuffix("/override")
                await _handle_admin_object_override(send, method, object_id, headers)
                return

            object_id = object_tail
            await _handle_admin_object(send, method, object_id, query, body, headers)
            return

        if path == http_api_contract.ADMIN_COLLECTIONS_PATH:
            await _handle_admin_collections(send, method, headers)
            return

        admin_collections_prefix = f"{http_api_contract.ADMIN_COLLECTIONS_PATH}/"
        if path.startswith(admin_collections_prefix):
            collection_tail = path.removeprefix(admin_collections_prefix)
            await _handle_admin_collection(send, method, collection_tail, query, body, headers)
            return

        if path == http_api_contract.ADMIN_SCHEMAS_PATH:
            await _handle_admin_schemas(send, method, headers)
            return

        admin_schemas_prefix = f"{http_api_contract.ADMIN_SCHEMAS_PATH}/"
        if path.startswith(admin_schemas_prefix):
            schema = path.removeprefix(admin_schemas_prefix)
            await _handle_admin_schema(send, method, schema, query, body, headers)
            return

        if path == http_api_contract.ADMIN_IDENTITY_ACCOUNTS_PATH:
            await _handle_admin_identity_accounts(send, method, headers)
            return

        admin_identity_accounts_prefix = f"{http_api_contract.ADMIN_IDENTITY_ACCOUNTS_PATH}/"
        if path.startswith(admin_identity_accounts_prefix):
            account_id = path.removeprefix(admin_identity_accounts_prefix)
            await _handle_admin_identity_account(send, method, account_id, headers)
            return

        if path == http_api_contract.ADMIN_IDENTITY_USERS_PATH:
            await _handle_admin_identity_users(send, method, query, headers)
            return

        admin_identity_users_prefix = f"{http_api_contract.ADMIN_IDENTITY_USERS_PATH}/"
        if path.startswith(admin_identity_users_prefix):
            user_id = path.removeprefix(admin_identity_users_prefix)
            await _handle_admin_identity_user(send, method, user_id, body, headers)
            return

        if path == http_api_contract.ADMIN_IDENTITY_SESSIONS_PATH:
            await _handle_admin_identity_sessions(send, method, headers)
            return

        admin_identity_sessions_prefix = f"{http_api_contract.ADMIN_IDENTITY_SESSIONS_PATH}/"
        if path.startswith(admin_identity_sessions_prefix):
            session_id = path.removeprefix(admin_identity_sessions_prefix)
            await _handle_admin_identity_session(send, method, session_id, headers)
            return

        if path == http_api_contract.ADMIN_IDENTITY_SOURCES_FORGET_PATH:
            await _handle_admin_identity_sources_forget(send, method, body, headers)
            return

        if path == http_api_contract.ADMIN_DEVICE_TOKENS_PATH:
            await _handle_admin_device_tokens(send, method, None, body, headers)
            return

        admin_device_tokens_prefix = f"{http_api_contract.ADMIN_DEVICE_TOKENS_PATH}/"
        if path.startswith(admin_device_tokens_prefix):
            await _handle_admin_device_tokens(
                send, method, path.removeprefix(admin_device_tokens_prefix), body, headers
            )
            return

        # The replication key admin routes (off unless DBBASIC_ENABLE_REPLICATION).
        if object_replication_journal.enabled():
            if path == http_api_contract.ADMIN_REPLICATION_PATH:
                await _handle_admin_replication(send, method, headers)
                return

            if path == http_api_contract.ADMIN_REPLICATION_KEYS_PATH:
                await _handle_admin_replication_keys(send, method, None, body, headers)
                return

            if path in _REPLICATION_ACTS:
                await _handle_admin_replication_act(send, method, path, body, headers)
                return

            admin_replication_keys_prefix = f"{http_api_contract.ADMIN_REPLICATION_KEYS_PATH}/"
            if path.startswith(admin_replication_keys_prefix):
                await _handle_admin_replication_keys(
                    send, method, path.removeprefix(admin_replication_keys_prefix), body, headers
                )
                return

        if path == http_api_contract.DAEMON_STATUS_PATH:
            await _handle_daemon_status(send, method, headers)
            return

        if path == http_api_contract.DAEMON_SCHEDULER_TASKS_PATH:
            await _handle_daemon_scheduler_tasks(send, method, query, body, headers)
            return

        daemon_scheduler_prefix = http_api_contract.DAEMON_SCHEDULER_TASKS_PATH + "/"
        if path.startswith(daemon_scheduler_prefix):
            task_id = path[len(daemon_scheduler_prefix):]
            await _handle_daemon_scheduler_task(send, method, task_id, body, headers)
            return

        if path == http_api_contract.DAEMON_QUEUE_MESSAGES_PATH:
            await _handle_daemon_queue_messages(send, method, query, body, headers)
            return

        daemon_queue_prefix = http_api_contract.DAEMON_QUEUE_MESSAGES_PATH + "/"
        if path.startswith(daemon_queue_prefix):
            message_id = path[len(daemon_queue_prefix):]
            await _handle_daemon_queue_message(send, method, message_id, body, headers)
            return

        if path == http_api_contract.PACKAGES_PATH:
            await _handle_packages(send, method, headers)
            return

        if path.startswith(f"{http_api_contract.PACKAGES_PATH}/"):
            package_tail = path.removeprefix(f"{http_api_contract.PACKAGES_PATH}/")
            package_parts = package_tail.split("/")
            if len(package_parts) == 2 and package_parts[1] == "install":
                await _handle_package_install(send, method, package_parts[0], body, headers)
            elif len(package_parts) == 2 and package_parts[1] == "restore":
                await _handle_package_restore(send, method, package_parts[0], body, headers)
            elif len(package_parts) == 2 and package_parts[1] == "changes":
                await _handle_package_changes(send, method, package_parts[0], query, headers)
            else:
                await _handle_package(send, method, package_tail, query, headers)
            return

        if path == http_api_contract.OBJECTS_PATH:
            if method == "GET":
                gate_error = _admin_token_gate_error(
                    headers,
                    f"Object listing requires {ADMIN_TOKEN_ENV}.",
                )
                if gate_error is not None:
                    # A signed-in user with a namespace sees their own
                    # objects and the system ones; never another user's.
                    list_user_id = _numeric_caller_user_id(headers)
                    if list_user_id is not None:
                        await _send_json(send, _list_objects_payload(owner_user_id=list_user_id))
                        return
                    status, message = gate_error
                    await _send_json(send, {"status": "error", "error": message}, status=status)
                    return

                await _send_json(send, _list_objects_payload(operator=True))
                return

            if method == "POST":
                await _handle_objects_post(send, body, headers)
                return

            await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
            return

        if path == http_api_contract.COLLECTIONS_PATH:
            await _handle_collections(send, method, headers)
            return

        if path.startswith(f"{http_api_contract.COLLECTIONS_PATH}/"):
            collection_path = path.removeprefix(f"{http_api_contract.COLLECTIONS_PATH}/")
            collection_parts = collection_path.split("/")
            if len(collection_parts) == 2 and collection_parts[1] == "changes":
                await _handle_collection_changes(
                    send,
                    method,
                    collection_parts[0],
                    query,
                    headers,
                )
                return

            if len(collection_parts) == 2 and collection_parts[1] == "records":
                await _handle_collection_records(
                    send,
                    method,
                    collection_parts[0],
                    query,
                    body,
                    headers,
                )
                return

            if (
                len(collection_parts) == 4
                and collection_parts[1] == "records"
                and collection_parts[3] == "changes"
            ):
                await _handle_collection_record_changes(
                    send,
                    method,
                    collection_parts[0],
                    collection_parts[2],
                    query,
                    headers,
                )
                return

            if len(collection_parts) == 3 and collection_parts[1] == "records":
                await _handle_collection_record(
                    send,
                    method,
                    collection_parts[0],
                    collection_parts[2],
                    body,
                    headers,
                )
                return

            collection = collection_path
            await _handle_collection_get(send, method, collection, headers)
            return

        if path == http_api_contract.SCHEMAS_PATH:
            await _handle_schemas(send, method, headers)
            return

        if path.startswith(f"{http_api_contract.SCHEMAS_PATH}/"):
            schema = path.removeprefix(f"{http_api_contract.SCHEMAS_PATH}/")
            await _handle_schema(send, method, schema, query, body, headers)
            return

        if path.startswith(f"{http_api_contract.OBJECTS_PATH}/"):
            object_id = path.removeprefix(f"{http_api_contract.OBJECTS_PATH}/")
            if _foreign_user_object(object_id, headers) and not _shared_run_request(
                object_id, method, query, body, headers
            ):
                await _send_foreign_user_object_not_found(send, object_id)
                return
            if (
                query.get("shares") == "true"
                and parse_user_object_id(object_id) is not None
                and (_env_enabled(USER_OBJECT_SHARING_ENV) or method in {"GET", "DELETE"})
            ):
                # Owner and operator only: _shared_run_request never admits
                # a grantee to this, so a share cannot be passed on. With
                # sharing off the owner still reads the list and revokes
                # (GET, DELETE): shares are kept while it is off, and an
                # owner must be able to clear them before it comes back on.
                # Every other method then, and a system object always, gets
                # `shares` as an ordinary query key, as before sharing existed.
                await _handle_object_shares(send, method, object_id, query, body, headers)
                return
            if method == "GET":
                await _handle_object_get(send, object_id, query, headers)
                return

            if method == "POST":
                await _handle_object_post(send, object_id, body, query, headers)
                return

            if method == "PUT" and query.get("source") == "true":
                await _handle_object_source_put(send, object_id, body, headers)
                return

            if method == "PUT":
                await _handle_object_body_method(send, object_id, "PUT", body, query, headers)
                return

            if method == "DELETE" and query.get("destroy") == "true":
                await _handle_object_destroy(send, object_id, headers)
                return

            if method == "DELETE":
                await _handle_object_body_method(send, object_id, "DELETE", body, query, headers)
                return

            await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
            return

        if await _handle_site_route(send, method, path, query, body, headers):
            return

        await _send_json(send, {"status": "error", "error": "Not found"}, status=404)
    finally:
        request_token.release()


async def _handle_site_route(
    send,
    method: str,
    path: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> bool:
    """Serve clean public URLs by resolving them to objects.

    Runs only after every built-in route family has declined the path, so
    reserved surfaces can never be shadowed. Resolution order: convention
    (`/about` -> `site_about`), then `site_routes` records patterns, then the
    `site_404` object. The resolved object executes through the normal
    execution path, so permission policy, audit, timeouts, and correlation
    ids all apply. Returns False when site routing is disabled or nothing
    resolves, leaving the plain JSON 404.
    """
    if not _env_enabled(SITE_ROUTES_ENV):
        return False

    if method not in {"GET", "POST", "PUT", "DELETE"}:
        return False

    site = object_site_routes.resolve_host(headers.get("host"), _site_host_records())
    params: dict[str, str] = {}
    target_id = object_site_routes.convention_object_id(
        path,
        prefix=site["prefix"],
        home=site["home"],
    )
    if target_id is None or resolve_object_id(target_id, get_object_roots()) is None:
        match = object_site_routes.match_records(
            path,
            _site_route_records(),
            host=site["host"],
        )
        if match is not None:
            target_id, params = match
        elif resolve_object_id(site["not_found"], get_object_roots()) is not None:
            target_id = site["not_found"]
            params = {"path": path}
        elif (
            site["not_found"] != object_site_routes.NOT_FOUND_OBJECT_ID
            and resolve_object_id(object_site_routes.NOT_FOUND_OBJECT_ID, get_object_roots())
            is not None
        ):
            target_id = object_site_routes.NOT_FOUND_OBJECT_ID
            params = {"path": path}
        else:
            return False

    try:
        if method == "GET":
            payload: dict[str, Any] = dict(query)
        else:
            payload = _parse_post_payload(body, query, headers)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return True

    payload.update(params)
    # The raw matched path, so a routed object can resolve a capture-LESS
    # route (an index/list view like /entities, whose views.route has no
    # {param}) -- route captures alone can only identify detail views. A
    # reserved, underscore-prefixed key (like _identity); objects that don't
    # need it ignore it. See view_render._resolve_view_and_record.
    payload["_path"] = path
    # App cookies, minus the identity session -- see _object_visible_cookies.
    # Without this a public page has no way to recognise a returning visitor:
    # the shop minted a new basket on every GET because the `cart` cookie the
    # browser was faithfully sending never reached the object.
    payload["_cookies"] = _object_visible_cookies(headers)

    permission_action = object_permissions.EXECUTE
    if method == "PUT":
        permission_action = object_permissions.UPDATE
    elif method == "DELETE":
        permission_action = object_permissions.DELETE

    await _execute_object_method(
        send,
        target_id,
        method,
        payload,
        headers,
        permission_action=permission_action,
        server_keys=("_path", "_cookies"),
    )
    return True


def _site_route_records() -> list[dict[str, Any]]:
    try:
        return object_records.read_collection_records(
            object_site_routes.SITE_ROUTES_COLLECTION,
            base_dir=_data_dir(),
        )
    except (ValueError, LookupError, OSError):
        return []


def _site_host_records() -> list[dict[str, Any]]:
    try:
        return object_records.read_collection_records(
            object_site_routes.SITE_HOSTS_COLLECTION,
            base_dir=_data_dir(),
        )
    except (ValueError, LookupError, OSError):
        return []


async def _handle_health(
    send,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if not _is_detailed_health(query):
        await _send_json(send, {"status": "ok", **_installed_facts()})
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Health capacity requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    payload = _health_payload(include_metrics=query.get("metrics") == "true")
    if query.get("metrics") == "true" and query.get("history") == "true":
        try:
            payload["history"] = object_metrics_history.read_history(
                base_dir=_data_dir(),
                limit=_query_int(query, "history_limit", default=360, minimum=1, maximum=2000),
            )
        except (OSError, ValueError):
            payload["history"] = []
    status_code = 503 if payload["status"] == "degraded" else 200
    await _send_json(send, payload, status=status_code)


def _is_detailed_health(query: dict[str, str]) -> bool:
    return query.get("capacity") == "true" or query.get("metrics") == "true"


async def _handle_identity(send, method: str, headers: dict[str, str]) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    subject, auth_method = _permission_identity(headers)
    await _send_json(
        send,
        {
            "status": "ok",
            "subject": _permission_subject_payload(subject),
            "auth": {
                "method": auth_method,
                "trusted_headers_enabled": _env_enabled(PERMISSION_TRUST_HEADERS_ENV),
                "trusted_headers_present": _trusted_identity_headers_present(headers),
            },
            "permissions": {
                "enforcement_enabled": _permission_enforcement_enabled(),
                "enforcement_requested": _permission_enforcement_requested(),
                "enforcement_blocked": _permission_enforcement_blocked(),
                "audit_enabled": _permission_audit_enabled(),
                "mode": _permission_mode(),
            },
        },
    )


async def _handle_identity_accounts(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Identity accounts require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            accounts = object_identity.list_accounts(base_dir=_data_dir())
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        await _send_json(
            send,
            {
                "status": "ok",
                "accounts": accounts,
                "count": len(accounts),
            },
        )
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            account = object_identity.create_account(payload, base_dir=_data_dir())
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return

        await _send_json(send, {"status": "ok", "account": account}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_identity_account(
    send,
    method: str,
    account_id: str,
    headers: dict[str, str],
    body: bytes = b"",
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Identity accounts require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    target_account_id, _, action = account_id.partition("/")
    if action == "status" and target_account_id:
        await _handle_identity_account_status(send, method, target_account_id, body, headers)
        return
    if action == "subscriptions" and target_account_id:
        await _handle_identity_account_subscriptions(send, method, target_account_id, body, headers)
        return

    if "/" in account_id or not account_id:
        await _send_json(send, {"status": "error", "error": "Invalid account id"}, status=400)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        account = object_identity.get_account(account_id, base_dir=_data_dir())
    except object_identity.InvalidIdentityPayloadError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_identity.AccountNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(send, {"status": "ok", "account": account})


async def _handle_identity_account_status(
    send,
    method: str,
    account_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Disable or re-enable one account (object_identity.set_account_status).

    The caller has already passed the admin gate (_handle_identity_account).
    Shaped like the user status route: POST or PUT {"status": ...}, unknown
    fields refused, one ops `auth` line naming the account and the actor. If
    the account is disabled but its users' sessions cannot be ended, the
    answer is a 500 that says so (and its own ops line), never "ok".
    """
    if method not in {"POST", "PUT"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if "/" in account_id:
        await _send_json(send, {"status": "error", "error": "Invalid account id"}, status=400)
        return
    actor_session = _current_identity_session(headers)
    actor = actor_session.user_id if actor_session is not None else "admin_token"
    actor_method = "admin_session" if actor_session is not None else "admin_token"
    try:
        payload = _parse_json_body(body)
        unsupported = sorted(set(payload) - {"status"})
        if unsupported:
            raise object_identity.InvalidIdentityPayloadError(
                f"Unsupported fields: {', '.join(unsupported)}"
            )
        result = object_identity.set_account_status(
            account_id, payload.get("status"), base_dir=_data_dir()
        )
    except object_identity.AccountSessionsNotEndedError as exc:
        _append_ops_auth_event(
            "account_sessions_not_ended",
            identifier=exc.account_id,
            user_id=actor,
            method=actor_method,
            label="account disabled; ending its users' sessions failed",
        )
        await _send_json(
            send,
            {
                "status": "error",
                "code": "account_sessions_not_ended",
                "error": str(exc),
                "account_id": exc.account_id,
                "account_disabled": True,
            },
            status=500,
        )
        return
    except object_identity.AccountNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    _append_ops_auth_event(
        "account_status_set",
        identifier=result["account"]["account_id"],
        user_id=actor,
        method=actor_method,
        label=f"status={result['account']['status']} sessions_revoked={result['sessions_revoked']}",
    )
    await _send_json(send, {"status": "ok", **result})


async def _handle_identity_account_subscriptions(
    send,
    method: str,
    account_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Replace one account's subscriptions (object_identity.set_account_subscriptions).

    The caller has already passed the admin gate (_handle_identity_account),
    the same gate as the status route. POST or PUT {"subscriptions": [...]},
    the whole list; unknown fields refused. The function writes the
    account_subscriptions_set ops line (actor, before, after) itself.
    """
    if method not in {"POST", "PUT"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if "/" in account_id:
        await _send_json(send, {"status": "error", "error": "Invalid account id"}, status=400)
        return
    actor_session = _current_identity_session(headers)
    actor = actor_session.user_id if actor_session is not None else "admin_token"
    actor_method = "admin_session" if actor_session is not None else "admin_token"
    try:
        payload = _parse_json_body(body)
        unsupported = sorted(set(payload) - {"subscriptions"})
        if unsupported:
            raise object_identity.InvalidIdentityPayloadError(
                f"Unsupported fields: {', '.join(unsupported)}"
            )
        if "subscriptions" not in payload:
            raise object_identity.InvalidIdentityPayloadError("subscriptions is required")
        result = object_identity.set_account_subscriptions(
            account_id,
            payload["subscriptions"],
            actor=actor,
            actor_method=actor_method,
            base_dir=_data_dir(),
        )
    except object_identity.AccountNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_identity_store_error(send, exc, headers)
        return
    await _send_json(send, {"status": "ok", **result})


async def _handle_identity_users(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Identity users require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            users = object_identity.list_users(
                account_id=query.get("account_id"),
                base_dir=_data_dir(),
            )
        except object_identity.InvalidIdentityPayloadError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return

        await _send_json(
            send,
            {
                "status": "ok",
                "users": users,
                "count": len(users),
            },
        )
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            user = object_identity.create_user(payload, base_dir=_data_dir())
        except object_identity.AccountNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            # create_user reads credentials, sessions and API keys for leftovers under the new id
            await _send_identity_store_error(send, exc, headers)
            return

        await _send_json(send, {"status": "ok", "user": user}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


def _service_keys_route_parts(user_id: str) -> tuple[str | None, str | None]:
    """Split '{user}/service-keys[/{service}]' route tails; (None, None) otherwise."""
    if "/service-keys" not in user_id:
        return None, None
    target, _, tail = user_id.partition("/service-keys")
    if "/" in target or not target:
        return None, None
    if tail == "":
        return target, None
    if tail.startswith("/") and tail.count("/") == 1 and len(tail) > 1:
        return target, tail[1:]
    return None, None


def _api_keys_route_parts(user_id: str) -> tuple[str | None, str | None]:
    """Split '{user}/api-keys[/{key_id}]' route tails; (None, None) otherwise."""
    if "/api-keys" not in user_id:
        return None, None
    target, _, tail = user_id.partition("/api-keys")
    if "/" in target or not target:
        return None, None
    if tail == "":
        return target, None
    if tail.startswith("/") and tail.count("/") == 1 and len(tail) > 1:
        return target, tail[1:]
    return None, None


async def _handle_identity_user_api_keys(
    send,
    method: str,
    user_id: str,
    key_id: str | None,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Self-service per-user API keys: create (raw token returned ONCE), list
    status, revoke. The token never appears again -- only its hash is stored.
    A signed-in user manages their own; the admin gate covers operator use."""
    session = _current_identity_session(headers)
    self_service = session is not None and session.user_id == user_id
    if not self_service:
        gate_error = _admin_token_gate_error(
            headers, "API keys require the account owner's session or the admin gate."
        )
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    if method == "GET" and key_id is None:
        try:
            keys = object_api_keys.list_api_keys(user_id, base_dir=_data_dir())
        except object_api_keys.InvalidApiKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        await _send_json(send, {"status": "ok", "user_id": user_id, "keys": keys})
        return

    if method in {"POST", "PUT"} and key_id is None:
        try:
            payload = _parse_json_body(body)
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        try:
            meta, raw_token = object_api_keys.create_api_key(
                user_id,
                payload.get("name"),
                base_dir=_data_dir(),
                require_known_user=_env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            )
        except object_identity.UserNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except object_api_keys.InvalidApiKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_identity.AccountUnusableError as exc:
            _log_account_unusable(exc, "api_key_mint")
            await _send_account_unusable(send, headers, exc)
            return
        _append_ops_auth_event(event="api_key_created", identifier=user_id, label=meta["key_id"])
        # The ONLY time the raw token is ever returned.
        await _send_json(send, {"status": "ok", "token": raw_token, **meta})
        return

    if method == "DELETE" and key_id is not None:
        try:
            deleted = object_api_keys.revoke_api_key(user_id, key_id, base_dir=_data_dir())
        except object_api_keys.InvalidApiKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        if not deleted:
            await _send_json(send, {"status": "error", "error": "No such API key"}, status=404)
            return
        _append_ops_auth_event(event="api_key_revoked", identifier=user_id, label=key_id)
        await _send_json(send, {"status": "ok", "deleted": True, "key_id": key_id})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_identity_user_service_keys(
    send,
    method: str,
    user_id: str,
    service: str | None,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Write-only per-user service keys: set, list status, delete — never read.

    A signed-in user manages their own keys; the admin gate covers operator
    use. Key material never appears in any response.
    """
    session = _current_identity_session(headers)
    self_service = session is not None and session.user_id == user_id
    if not self_service:
        gate_error = _admin_token_gate_error(
            headers, "Service keys require the account owner's session or the admin gate."
        )
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    if method == "GET" and service is None:
        try:
            statuses = object_service_keys.list_service_key_status(
                user_id, base_dir=_data_dir()
            )
        except object_service_keys.InvalidServiceKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        await _send_json(send, {"status": "ok", "user_id": user_id, "services": statuses})
        return

    if method in {"PUT", "POST"} and service is None:
        try:
            payload = _parse_json_body(body)
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        if object_service_keys.is_reserved_service(payload.get("service")):
            await _send_json(
                send,
                {"status": "error", "error": "That service name is reserved for platform-owned secrets."},
                status=403,
            )
            return
        try:
            result = object_service_keys.set_service_key(
                user_id,
                payload.get("service"),
                payload.get("key"),
                base_dir=_data_dir(),
            )
        except object_service_keys.InvalidServiceKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        _append_ops_auth_event(
            event="service_key_set",
            identifier=user_id,
            label=result["service"],
        )
        await _send_json(send, {"status": "ok", **result})
        return

    if method == "DELETE" and service is not None:
        if object_service_keys.is_reserved_service(service):
            await _send_json(
                send,
                {"status": "error", "error": "That service name is reserved for platform-owned secrets."},
                status=403,
            )
            return
        try:
            deleted = object_service_keys.remove_service_key(
                user_id, service, base_dir=_data_dir()
            )
        except object_service_keys.InvalidServiceKeyError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        if not deleted:
            await _send_json(
                send, {"status": "error", "error": "No key stored for that service"}, status=404
            )
            return
        _append_ops_auth_event(
            event="service_key_removed",
            identifier=user_id,
            label=service,
        )
        await _send_json(send, {"status": "ok", "deleted": True, "service": service})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_identity_user(
    send,
    method: str,
    user_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    service_keys_target, service_name = _service_keys_route_parts(user_id)
    if service_keys_target is not None:
        await _handle_identity_user_service_keys(
            send, method, service_keys_target, service_name, body, headers
        )
        return

    api_keys_target, api_key_id = _api_keys_route_parts(user_id)
    if api_keys_target is not None:
        await _handle_identity_user_api_keys(
            send, method, api_keys_target, api_key_id, body, headers
        )
        return

    gate_error = _admin_token_gate_error(headers, f"Identity users require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if user_id.endswith("/password"):
        target_user_id = user_id.removesuffix("/password")
        if "/" in target_user_id or not target_user_id:
            await _send_json(send, {"status": "error", "error": "Invalid user id"}, status=400)
            return
        await _handle_identity_user_password(send, method, target_user_id, body, headers)
        return

    target_user_id, _, action = user_id.partition("/")
    if action in IDENTITY_USER_ADMIN_ACTIONS and target_user_id:
        await _handle_identity_user_admin_action(send, method, target_user_id, action, body, headers)
        return

    if "/" in user_id or not user_id:
        await _send_json(send, {"status": "error", "error": "Invalid user id"}, status=400)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        user = object_identity.get_user(user_id, base_dir=_data_dir())
    except object_identity.InvalidIdentityPayloadError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_identity.UserNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_identity_store_error(send, exc, headers)
        return

    await _send_json(send, {"status": "ok", "user": user})


IDENTITY_USER_ADMIN_ACTIONS = frozenset({"status", "roles", "offboard"})
_IDENTITY_USER_ACTION_FIELDS = {
    "status": {"status"},
    "roles": {"roles"},
    "offboard": {"clear_roles", "reason"},
}


async def _handle_identity_user_admin_action(
    send,
    method: str,
    user_id: str,
    action: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Admin writes to one user: set status, set roles, offboard.

    The caller has already passed the admin gate (_handle_identity_user).
    These exist because there was no supported way to take access away: a
    tester offboarding someone had to edit users.tsv in-process, and the
    status they set did not even stop the user's keys (object_identity
    change_user_status). Each writes one ops `auth` line naming the target,
    the actor and what was revoked, so "who removed Bob, and when" has an
    answer in GET /admin/ops?kind=auth.

    Unknown body fields are refused rather than ignored: `{"role": [...]}`
    silently doing nothing is how an offboarding is believed done and is not.
    """
    if method not in {"POST", "PUT"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if "/" in user_id:
        await _send_json(send, {"status": "error", "error": "Invalid user id"}, status=400)
        return
    try:
        payload = _parse_json_body(body)
        unsupported = sorted(set(payload) - _IDENTITY_USER_ACTION_FIELDS[action])
        if unsupported:
            raise object_identity.InvalidIdentityPayloadError(
                f"Unsupported fields: {', '.join(unsupported)}"
            )
        if action == "status":
            result = object_identity.change_user_status(
                user_id, payload.get("status"), base_dir=_data_dir()
            )
            detail = f"status={result['user']['status']}"
        elif action == "roles":
            if "roles" not in payload:
                raise object_identity.InvalidIdentityPayloadError("roles is required")
            result = object_identity.set_user_roles(
                user_id, payload.get("roles"), base_dir=_data_dir()
            )
            detail = f"roles={','.join(result['user']['roles'])}"
        else:
            clear_roles = payload.get("clear_roles", False)
            if not isinstance(clear_roles, bool):
                raise object_identity.InvalidIdentityPayloadError("clear_roles must be true or false")
            reason = payload.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise object_identity.InvalidIdentityPayloadError("reason must be a string")
            result = object_identity.offboard_user(
                user_id, clear_roles=clear_roles, base_dir=_data_dir()
            )
            detail = "status=disabled"
            if result["roles_cleared"]:
                detail += f" roles_cleared={','.join(result['roles_cleared'])}"
            if reason and reason.strip():
                detail += f" reason={' '.join(reason.split())[:200]}"
    except object_identity.UserNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except (ValueError, OSError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    actor_session = _current_identity_session(headers)
    actor = actor_session.user_id if actor_session is not None else "admin_token"
    counts = f"sessions_revoked={result.get('sessions_revoked', 0)}"
    if "api_keys_revoked" in result:
        counts += f" api_keys_revoked={result['api_keys_revoked']}"
    _append_ops_auth_event(
        event={"status": "user_status_set", "roles": "user_roles_set", "offboard": "user_offboarded"}[action],
        identifier=result["user"]["user_id"],
        user_id=actor,
        method="admin_session" if actor_session is not None else "admin_token",
        label=f"{detail} {counts}",
    )
    await _send_json(send, {"status": "ok", **result})


async def _handle_identity_user_password(
    send,
    method: str,
    user_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Set (POST) or remove (DELETE) one user's password; admin only.

    Either ends the user's sessions (object_credentials does it, for every
    path that writes a password). The one exception: a signed-in admin
    changing their OWN password keeps the session the request came with, so
    the page they are on keeps working; every other session of theirs ends.
    With the admin token, or for another user, every session ends. API keys
    are not touched. If the password is written but the sessions cannot be
    ended the answer is a 500 saying exactly that, never "ok".
    """
    actor_session = _current_identity_session(headers)
    actor = actor_session.user_id if actor_session is not None else "admin_token"
    try:
        user = object_identity.get_user(user_id, base_dir=_data_dir())
    except object_identity.InvalidIdentityPayloadError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_identity.UserNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            password = payload.get("password")
            result = object_credentials.set_password(
                user["user_id"],
                password,
                base_dir=_data_dir(),
                keep_session_id=_own_session_id(actor_session, user["user_id"]),
            )
        except object_credentials.SessionRevocationError as exc:
            await _send_password_sessions_not_ended(send, exc, user["user_id"], actor, "set")
            return
        except object_credentials.InvalidPasswordError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return

        _append_ops_auth_event(
            "user_password_set",
            identifier=result["user_id"],
            user_id=actor,
            method="admin_session" if actor_session is not None else "admin_token",
            label=f"operation={result['operation']} sessions_revoked={result['sessions_revoked']}",
        )
        await _send_json(
            send,
            {
                "status": "ok",
                "user_id": result["user_id"],
                "operation": result["operation"],
                "updated_at": result["updated_at"],
                "sessions_revoked": result["sessions_revoked"],
            },
        )
        return

    if method == "DELETE":
        try:
            removed = object_credentials.remove_password(
                user["user_id"],
                base_dir=_data_dir(),
                keep_session_id=_own_session_id(actor_session, user["user_id"]),
            )
        except object_credentials.SessionRevocationError as exc:
            await _send_password_sessions_not_ended(send, exc, user["user_id"], actor, "removed")
            return
        except object_credentials.InvalidPasswordError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return

        if removed:
            _append_ops_auth_event(
                "user_password_removed",
                identifier=user["user_id"],
                user_id=actor,
                method="admin_session" if actor_session is not None else "admin_token",
            )
        await _send_json(
            send,
            {
                "status": "ok",
                "user_id": user["user_id"],
                "removed": removed,
            },
        )
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


def _own_session_id(
    actor_session: object_identity.IdentitySession | None, target_user_id: str
) -> str | None:
    """The caller's session id when they are changing their own password, else None."""
    if actor_session is not None and actor_session.user_id == target_user_id:
        return actor_session.session_id
    return None


async def _send_password_sessions_not_ended(
    send, exc: Exception, user_id: str, actor: str, operation: str
) -> None:
    _append_ops_auth_event(
        "user_password_sessions_not_ended",
        identifier=user_id,
        user_id=actor,
        label=f"password {operation}; revoking the user's sessions failed",
    )
    await _send_json(
        send,
        {
            "status": "error",
            "code": "password_sessions_not_ended",
            "error": str(exc),
            "user_id": user_id,
            "password_changed": True,
        },
        status=500,
    )


async def _handle_identity_sessions(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Identity sessions require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            sessions = object_identity.list_sessions(base_dir=_data_dir())
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        await _send_json(
            send,
            {
                "status": "ok",
                "sessions": sessions,
                "count": len(sessions),
            },
        )
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            result = object_identity.create_session(
                payload,
                base_dir=_data_dir(),
                require_known_user=_env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            )
        except object_identity.UserNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except object_identity.AccountNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except object_identity.AccountUnusableError as exc:
            _log_account_unusable(exc, "admin_session_mint")
            await _send_account_unusable(send, headers, exc)
            return
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return

        await _send_json(send, {"status": "ok", **result}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_identity_session(
    send,
    method: str,
    session_id: str,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Identity sessions require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if "/" in session_id or not session_id:
        await _send_json(send, {"status": "error", "error": "Invalid session id"}, status=400)
        return

    if method == "GET":
        try:
            session = object_identity.get_session(session_id, base_dir=_data_dir())
        except object_identity.InvalidSessionPayloadError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_identity.SessionNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return

        await _send_json(send, {"status": "ok", "session": session})
        return

    if method == "DELETE":
        try:
            session = object_identity.revoke_session(session_id, base_dir=_data_dir())
        except object_identity.InvalidSessionPayloadError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_identity.SessionNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return

        await _send_json(send, {"status": "ok", "session": session})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_identity_current_session(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method not in {"GET", "POST", "DELETE"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if method == "POST":
        try:
            peeked_payload = _parse_json_body(body)
        except ValueError:
            peeked_payload = None
        if isinstance(peeked_payload, dict) and "password" in peeked_payload:
            await _handle_identity_password_login(send, peeked_payload)
            return

        gate_error = _session_login_gate_error(headers)
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return

        try:
            payload = _parse_json_body(body)
            result = object_identity.create_session(
                _identity_session_login_payload(payload),
                base_dir=_data_dir(),
                require_known_user=True,
            )
        except object_identity.UserNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except object_identity.AccountNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except object_identity.AccountUnusableError as exc:
            _log_account_unusable(exc, "session_login")
            await _send_account_unusable(send)
            return
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError:
            await _send_identity_store_unavailable(send)
            return

        _append_ops_auth_event(
            "session_minted",
            user_id=result["session"]["user_id"],
            method="session_login",
            label=result["session"].get("label"),
        )
        await _send_json(send, {"status": "ok", **result}, status=201)
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send,
            {"status": "error", "error": "Active session token required"},
            status=401,
        )
        return

    if method == "GET":
        await _send_json(send, {"status": "ok", "session": session.public_payload()})
        return

    try:
        revoked = object_identity.revoke_session(session.session_id, base_dir=_data_dir())
    except (object_identity.InvalidSessionPayloadError, object_identity.SessionNotFoundError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(send, {"status": "ok", "session": revoked})


async def _handle_identity_password_login(
    send,
    payload: dict[str, Any],
) -> None:
    if not _env_enabled(PASSWORD_LOGIN_ENV):
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Password login is disabled. Set {PASSWORD_LOGIN_ENV}=true.",
            },
            status=403,
        )
        return

    try:
        login = _identity_password_login_payload(payload)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    attempted = login["user_id"] or login["email"] or ""
    if _login_locked(attempted):
        _append_ops_auth_event("login_locked", identifier=attempted, method="password")
        await _send_json(
            send,
            {"status": "error", "error": LOGIN_LOCKED_MESSAGE},
            status=429,
        )
        return

    user = _password_login_user(login)
    lookup_user_id = user["user_id"] if user is not None else "__unknown_password_login__"
    verified = object_credentials.verify_password(
        lookup_user_id,
        login["password"],
        base_dir=_data_dir(),
    )

    if user is None or not verified:
        _append_ops_auth_event("login_failed", identifier=attempted, method="password")
        await asyncio.sleep(PASSWORD_LOGIN_FAILURE_DELAY_SECONDS)
        await _send_json(send, {"status": "error", "error": "Invalid credentials"}, status=401)
        return

    try:
        result = object_identity.create_session(
            {
                "user_id": user["user_id"],
                "label": login["label"],
                "ttl_seconds": login["ttl_seconds"],
            },
            base_dir=_data_dir(),
            require_known_user=True,
        )
    except object_identity.AccountUnusableError as exc:
        # Only after the right password: nobody learns of it without one.
        _log_account_unusable(exc, "password")
        await _send_account_unusable(send)
        return
    except OSError:
        await _send_identity_store_unavailable(send)
        return
    except ValueError:
        _append_ops_auth_event("login_failed", identifier=attempted, method="password")
        await asyncio.sleep(PASSWORD_LOGIN_FAILURE_DELAY_SECONDS)
        await _send_json(send, {"status": "error", "error": "Invalid credentials"}, status=401)
        return

    _append_ops_auth_event(
        "login_succeeded",
        identifier=attempted,
        user_id=user["user_id"],
        method="password",
        label=login["label"],
    )
    await _send_json(send, {"status": "ok", **result}, status=201)


def _identity_password_login_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    allowed_keys = {"user_id", "email", "password", "label", "ttl_seconds"}
    unexpected = sorted(set(payload) - allowed_keys)
    if unexpected:
        raise ValueError(f"Unsupported password login fields: {', '.join(unexpected)}")

    password = payload.get("password")
    if not isinstance(password, str) or not password:
        raise ValueError("password must be a non-empty string")

    user_id = payload.get("user_id")
    email = payload.get("email")
    if (user_id is None) == (email is None):
        raise ValueError("Provide exactly one of user_id or email")

    label = payload.get("label")
    if label is not None and not isinstance(label, str):
        raise ValueError("label must be a string")

    return {
        "user_id": user_id,
        "email": email,
        "password": password,
        "label": label or "password login",
        "ttl_seconds": payload.get("ttl_seconds"),
    }


# Request headers a webhook object may see. A deliberate SAFELIST rather
# than everything-minus-secrets: providers sign with headers like
# stripe-signature / x-hub-signature-256, and content negotiation needs
# content-type -- but authorization and cookie belong to OUR callers, and
# handing them to package code would turn a webhook object into a
# credential tap. Extending this list is a conscious act, not a default.
_WEBHOOK_HEADER_SAFELIST = (
    "content-type",
    "user-agent",
    "stripe-signature",
    "x-hub-signature-256",
    "x-signature",
    "x-request-id",
    "idempotency-key",
)


async def _handle_webhook(
    send,
    method: str,
    name: str,
    body: bytes,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    """POST /webhooks/{name} -> execute the `webhook_{name}` object with the
    RAW request body.

    The one thing webhook objects need that no other route provides:
    provider signatures (Stripe, GitHub, Twilio) are HMACs over the exact
    bytes on the wire, and every other path parses the body before the
    object runs, destroying the thing that must be verified. This endpoint
    is deliberately provider-neutral core plumbing -- it knows nothing
    about Stripe; it delivers bytes and safelisted headers to an object a
    package ships, and the object owns verification and meaning.

    Security posture: webhooks are unauthenticated BY NATURE (the caller
    is a payment processor, not a user), so authenticity comes from the
    object verifying a signature over the raw body -- which is exactly why
    the body must arrive unparsed. The object still needs an explicit
    public-execute permission rule (no rule, no execution), the body-size
    limit already applied upstream holds, and the response is always JSON
    with no reflection of the input.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    clean = name.strip("/")
    if not clean or "/" in clean or not clean.replace("-", "_").replace("_", "a").isalnum():
        await _send_json(send, {"status": "error", "error": "Unknown webhook"}, status=404)
        return
    object_id = f"webhook_{clean.replace('-', '_')}"
    if resolve_object_id(object_id, get_object_roots()) is None:
        await _send_json(send, {"status": "error", "error": "Unknown webhook"}, status=404)
        return

    payload: dict[str, Any] = dict(query)
    payload["_raw_body"] = body.decode("utf-8", "replace")
    payload["_headers"] = {
        key: value for key, value in headers.items()
        if key.lower() in _WEBHOOK_HEADER_SAFELIST
    }
    await _execute_object_method(
        send,
        object_id,
        "POST",
        payload,
        headers,
        permission_action=object_permissions.EXECUTE,
    )


async def _handle_exchange_profile(send, method: str, headers: dict[str, str]) -> None:
    """GET /.well-known/dbbasic -> the box's public exchange profile.

    Box-to-box exchange (docs/box-to-box-exchange.md) identifies a company by
    its domain and publishes the keys partners pin at this well-known path.
    The core only routes it: the profile belongs to the app-exchange package
    (site_exchange_profile), and a box without that package answers 404, as
    a box without a webhook object does at /webhooks/{name}. The object
    still needs its public-execute rule, like any other.
    """
    if method not in {"GET", "HEAD"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    object_id = http_api_contract.EXCHANGE_PROFILE_OBJECT_ID
    if resolve_object_id(object_id, get_object_roots()) is None:
        await _send_json(send, {"status": "error", "error": "Not found"}, status=404)
        return
    await _execute_object_method(
        send, object_id, "GET", {}, headers, permission_action=object_permissions.EXECUTE)


async def _handle_mcp(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    protocol_header = headers.get("mcp-protocol-version", "").strip()
    if protocol_header and protocol_header not in object_mcp.SUPPORTED_MCP_PROTOCOL_VERSIONS:
        await _send_json(
            send,
            object_mcp.jsonrpc_error(
                -32600, f"Unsupported MCP protocol version: {protocol_header}"
            ),
            status=400,
        )
        return

    gate_error = _admin_token_gate_error(headers, f"MCP requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, object_mcp.jsonrpc_error(-32000, message), status=status)
        return

    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        await _send_json(send, object_mcp.jsonrpc_error(-32700, "Parse error"))
        return

    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        await _send_json(
            send,
            object_mcp.jsonrpc_error(-32600, "Invalid Request: missing jsonrpc 2.0"),
        )
        return

    rpc_method = message.get("method")
    params = message.get("params") or {}
    request_id = message.get("id")

    if not isinstance(rpc_method, str) or not rpc_method:
        await _send_json(
            send,
            object_mcp.jsonrpc_error(-32600, "Invalid Request: missing method", request_id),
        )
        return

    if rpc_method.startswith("notifications/"):
        await _send_response(send, status=202, headers=[], body=b"")
        return

    if rpc_method == "initialize":
        session_id = headers.get("mcp-session-id", "").strip() or object_ids.new_uuid4()
        await _send_json(
            send,
            object_mcp.jsonrpc_response(object_mcp.handle_initialize(params), request_id),
            headers=[("mcp-session-id", session_id)],
        )
        return

    if rpc_method == "tools/list":
        await _send_json(
            send,
            object_mcp.jsonrpc_response(object_mcp.handle_tools_list(), request_id),
        )
        return

    if rpc_method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            route_method, path, query_string, route_body = object_mcp.tool_route(
                tool_name, arguments
            )
        except ValueError as exc:
            await _send_json(
                send,
                object_mcp.jsonrpc_response(
                    {
                        "content": [
                            {"type": "text", "text": json.dumps({"error": str(exc)})}
                        ],
                        "isError": True,
                    },
                    request_id,
                ),
            )
            return

        status, payload = await _internal_request(
            route_method,
            path,
            query_string,
            route_body,
            authorization=headers.get("authorization", ""),
        )
        await _send_json(
            send,
            object_mcp.jsonrpc_response(
                object_mcp.tool_result_content(status, payload), request_id
            ),
        )
        return

    await _send_json(
        send,
        object_mcp.jsonrpc_error(-32601, f"Method not found: {rpc_method}", request_id),
    )


async def _internal_request(
    method: str,
    path: str,
    query_string: str,
    body: bytes,
    *,
    authorization: str,
) -> tuple[int, Any]:
    """Dispatch one request through the server's own routing.

    Used by the MCP layer so tool calls hit the exact same gates, permission
    checks, audit trail, and correlation ids as external HTTP callers.
    """
    messages: list[dict[str, Any]] = []
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope_headers = [(b"content-type", b"application/json")]
    if authorization:
        scope_headers.append((b"authorization", authorization.encode("latin-1")))

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string.encode("utf-8"),
        "headers": scope_headers,
        "client": ("127.0.0.1", 0),
    }
    await app(scope, receive, send)

    status = 500
    for message in messages:
        if message["type"] == "http.response.start":
            status = message["status"]
            break
    raw = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    try:
        payload: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = raw.decode("utf-8", errors="replace")
    return status, payload


async def _handle_login(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "GET":
        if not _env_enabled(PASSWORD_LOGIN_ENV):
            await _send_login_page(send, error="Password login is disabled on this server.", status=403)
            return
        if _current_identity_session(headers) is not None:
            await _send_redirect(send, _safe_next_path(query.get("next")))
            return
        error = None
        notice = None
        if query.get("error") == "locked":
            error = LOGIN_LOCKED_MESSAGE
        elif query.get("error") == "account":
            error = ACCOUNT_UNUSABLE_MESSAGE
        elif query.get("error"):
            error = "Invalid email or password."
        elif query.get("reset"):
            notice = "Your password was changed. Sign in with the new one."
        elif query.get("verified"):
            notice = "Your email address is confirmed. Sign in to continue."
        await _send_login_page(send, error=error, notice=notice, next_path=_safe_next_path(query.get("next")))
        return

    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if not _env_enabled(PASSWORD_LOGIN_ENV):
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Password login is disabled. Set {PASSWORD_LOGIN_ENV}=true.",
            },
            status=403,
        )
        return

    form = _parse_form_body(body, headers)
    if form is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Login form must be application/x-www-form-urlencoded; JSON clients should use POST /identity/session.",
            },
            status=400,
        )
        return

    next_path = _safe_next_path(form.get("next"))
    email = (form.get("email") or "").strip()
    password = form.get("password") or ""
    failure_location = f"{http_api_contract.LOGIN_PATH}?error=1"
    if next_path != "/":
        failure_location += f"&next={urllib.parse.quote(next_path)}"

    if not email or not password:
        await _send_redirect(send, failure_location)
        return

    if _login_locked(email):
        _append_ops_auth_event("login_locked", identifier=email, method="password_form")
        locked_location = f"{http_api_contract.LOGIN_PATH}?error=locked"
        if next_path != "/":
            locked_location += f"&next={urllib.parse.quote(next_path)}"
        await _send_redirect(send, locked_location)
        return

    login = {"user_id": None, "email": email, "password": password}
    user = _password_login_user(login)
    lookup_user_id = user["user_id"] if user is not None else "__unknown_password_login__"
    verified = object_credentials.verify_password(lookup_user_id, password, base_dir=_data_dir())

    if user is None or not verified:
        _append_ops_auth_event("login_failed", identifier=email, method="password_form")
        await asyncio.sleep(PASSWORD_LOGIN_FAILURE_DELAY_SECONDS)
        await _send_redirect(send, failure_location)
        return

    try:
        result = object_identity.create_session(
            {"user_id": user["user_id"], "label": "browser login"},
            base_dir=_data_dir(),
            require_known_user=True,
        )
    except object_identity.AccountUnusableError as exc:
        # Only after the right password: nobody learns of it without one.
        _log_account_unusable(exc, "password_form")
        account_location = f"{http_api_contract.LOGIN_PATH}?error=account"
        if next_path != "/":
            account_location += f"&next={urllib.parse.quote(next_path)}"
        await _send_redirect(send, account_location)
        return
    except OSError:
        await _send_identity_store_unavailable(send)
        return
    except ValueError:
        _append_ops_auth_event("login_failed", identifier=email, method="password_form")
        await asyncio.sleep(PASSWORD_LOGIN_FAILURE_DELAY_SECONDS)
        await _send_redirect(send, failure_location)
        return

    _append_ops_auth_event(
        "login_succeeded",
        identifier=email,
        user_id=user["user_id"],
        method="password_form",
        label="browser login",
    )
    await _send_redirect(
        send,
        next_path if next_path != "/" else _landing_path(),
        extra_headers=[
            _session_cookie_header(
                result["token"],
                max_age=object_identity.DEFAULT_SESSION_TTL_SECONDS,
            )
        ],
    )


def _landing_path_blockers() -> list[str]:
    value = (os.environ.get(LANDING_PATH_ENV) or "").strip()
    if value and _safe_next_path(value) != value:
        return [f"{LANDING_PATH_ENV} must be a path on this site, starting with a single /; it is ignored and the homepage is used."]
    return []


def _signup_blockers() -> list[str]:
    try:
        policy = object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError):
        return ["The permission policy could not be read."]
    return _landing_path_blockers() + object_signup.signup_blockers(
        policy=policy,
        enforcement_enabled=_permission_enforcement_enabled(),
        password_login_enabled=_env_enabled(PASSWORD_LOGIN_ENV),
        base_dir=_data_dir(),
    )


def _password_reset_blockers() -> list[str]:
    return object_signup.reset_blockers(
        password_login_enabled=_env_enabled(PASSWORD_LOGIN_ENV),
        base_dir=_data_dir(),
    )


def _signup_available() -> bool:
    return object_signup.env_enabled(object_signup.SIGNUP_ENV) and not _signup_blockers()


def _password_reset_available() -> bool:
    return object_signup.env_enabled(object_signup.PASSWORD_RESET_ENV) and not _password_reset_blockers()


def _signup_rate_limited(identity: str, limit: int) -> bool:
    """One hourly bucket per identity; fails closed, as a public write should."""
    result = object_rate_limit.check_rate_limit(
        directory=_rate_limit_dir(),
        identity=identity,
        limit=limit,
        window_seconds=3600,
        fail_closed=True,
    )
    return not result.allowed


def _email_address_rate_limited(email: str) -> bool:
    return _signup_rate_limited(f"signup-email:{object_identity.email_key(email)}", EMAILS_PER_HOUR_PER_ADDRESS)


def _send_verification_link(user: Mapping[str, Any]) -> bool:
    """Email a fresh confirmation link; False when email can't go out or the address hit its hourly limit."""
    email = user.get("email") or ""
    base_url = object_signup.public_url()
    if not email or base_url is None or object_signup.email_blockers(base_dir=_data_dir()):
        return False
    if _email_address_rate_limited(email):
        return False
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], email, base_dir=_data_dir())
    object_signup.send(email, object_signup.verification_email(base_url, token), base_dir=_data_dir())
    return True


def _same_origin_form(headers: dict[str, str]) -> bool:
    """These forms sign a browser in or change a password, so a POST from
    another site is refused whether or not a session cookie is present."""
    return _cookie_request_origin_allowed(headers)


async def _send_signup_unavailable(send) -> None:
    inner = """<div class="panel"><h1>Sign up</h1>
<p>New accounts can't be created on this server.</p>
<p class="links"><a href="/login">Sign in</a></p></div>"""
    await _send_auth_page(send, "Sign up", inner, status=403)


async def _send_signup_page(send, *, error: str | None = None, email: str = "", status: int = 200) -> None:
    inner = f"""<form method="post" action="{html.escape(http_api_contract.SIGNUP_PATH, quote=True)}">
<h1>Create an account</h1>
{_message_block(error)}
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="email" required autofocus value="{html.escape(email, quote=True)}">
<p>We'll email you a link. You choose your password there, once the link shows the address is yours.</p>
<button type="submit">Create account</button>
<p class="links"><a href="{html.escape(http_api_contract.LOGIN_PATH, quote=True)}">Already have an account? Sign in</a></p>
</form>"""
    await _send_auth_page(send, "Create an account", inner, status=status)


async def _send_check_email_page(send, title: str, message: str) -> None:
    inner = f"""<div class="panel"><h1>{html.escape(title)}</h1>
<p>{html.escape(message)}</p>
<p>Nothing there? Check your spam folder. The link works once.</p>
<p class="links"><a href="{html.escape(http_api_contract.LOGIN_PATH, quote=True)}">Back to sign in</a></p></div>"""
    await _send_auth_page(send, title, inner)


async def _handle_signup(scope, send, method: str, query: dict[str, str], body: bytes, headers: dict[str, str]) -> None:
    if method not in ("GET", "POST"):
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not _signup_available():
        await _send_signup_unavailable(send)
        return
    if method == "GET":
        if query.get("sent"):
            await _send_check_email_page(
                send,
                "Check your email",
                "We've sent a link to the address you gave. Open it to confirm the address and choose your password.",
            )
            return
        await _send_signup_page(send)
        return

    form = _parse_form_body(body, headers)
    if form is None or not _same_origin_form(headers):
        await _send_signup_page(send, error="That form couldn't be read. Please try again.", status=400)
        return
    email = (form.get("email") or "").strip()

    if _signup_rate_limited(f"signup-ip:{_client_ip(scope, headers)}", SIGNUP_ATTEMPTS_PER_HOUR_PER_IP):
        await _send_signup_page(send, error="Too many sign-ups from here. Try again in an hour.", email=email, status=429)
        return
    try:
        result = object_signup.register(email, base_dir=_data_dir())
    except object_signup.SignupError as exc:
        await _send_signup_page(send, error=str(exc), email=email, status=400)
        return

    user = result["user"]
    _append_ops_auth_event(f"signup_{result['outcome']}", identifier=email, user_id=user["user_id"], method="signup_form")
    # every outcome looks the same from here; only the mailbox learns which it was
    if result["outcome"] in ("created", "pending"):
        _send_verification_link(user)
    elif not _email_address_rate_limited(email):
        object_signup.send(
            user["email"],
            object_signup.already_registered_email(object_signup.public_url() or "", _password_reset_available()),
            base_dir=_data_dir(),
        )
    await _send_redirect(send, f"{http_api_contract.SIGNUP_PATH}?sent=1")


def _installed_facts() -> dict[str, str]:
    """What /health adds for an installer checking its work: the release and commit that
    scripts/install.sh wrote (data/installed.json), and whether setup is still waiting. Nothing
    when the server wasn't installed that way."""
    facts: dict[str, str] = {}
    try:
        with open(os.path.join(_data_dir(), "installed.json"), encoding="utf-8") as handle:
            installed = json.load(handle)
    except (OSError, ValueError):
        installed = {}
    if isinstance(installed, dict):
        for key, pattern in (("release", r"[0-9A-Za-z._-]{1,64}"), ("commit", r"[0-9a-f]{40}")):
            value = installed.get(key)
            if isinstance(value, str) and re.fullmatch(pattern, value):
                facts[key] = value
    if object_setup.waiting(_data_dir()):
        facts["setup"] = "waiting"
    return facts


async def _send_setup_waiting(send, method: str, headers: dict[str, str]) -> None:
    if method in ("GET", "HEAD") and "text/html" in headers.get("accept", ""):
        await _send_redirect(send, object_setup.SETUP_PATH)
        return
    await _send_json(
        send,
        {"status": "error", "error": "This server is waiting for its owner to finish setup.",
         "setup": object_setup.SETUP_PATH},
        status=503,
    )


# Fills the code in from the address the installer gave (/setup#code=...), then takes it out of the
# address bar and history. The part after # is never sent to any server, so the code stays out of logs.
_SETUP_PAGE_SCRIPT = """<script>
(function () {
  function take() {
    var m = /(?:^#|&)code=([0-9A-Za-z-]+)/.exec(location.hash || "");
    if (!m) return;
    var box = document.getElementById("code");
    if (box && !box.value) box.value = m[1];
    history.replaceState(null, "", location.pathname);
    var next = document.getElementById("email");
    if (next) next.focus();
  }
  take();
  // the link opened on this same page (only the part after # changed) loads nothing new: read it then too
  window.addEventListener("hashchange", take);
})();
</script>"""


async def _send_setup_page(send, *, error: str | None = None, code: str = "", email: str = "",
                           display_name: str = "", status: int = 200) -> None:
    inner = f"""<form method="post" action="{html.escape(object_setup.SETUP_PATH, quote=True)}" autocomplete="off">
<h1>Set up your server</h1>
{_message_block(error)}
<p>You'll be its first admin. Choose the email and password you'll sign in with.</p>
<label for="code">Setup code</label>
<input id="code" name="code" type="text" required spellcheck="false" autocapitalize="characters" maxlength="40" value="{html.escape(code, quote=True)}">
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required value="{html.escape(email, quote=True)}">
<label for="display_name">Name <small>(optional)</small></label>
<input id="display_name" name="display_name" type="text" autocomplete="name" maxlength="100" value="{html.escape(display_name, quote=True)}">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="new-password" minlength="{object_credentials.MIN_PASSWORD_LENGTH}" required>
<button type="submit">Make me the admin</button>
<p>The setup code came with your install. It works once.</p>
</form>{_SETUP_PAGE_SCRIPT}"""
    await _send_auth_page(send, "Set up your server", inner, status=status)


async def _handle_setup(scope, send, method: str, body: bytes, headers: dict[str, str]) -> None:
    """The first admin of a one-click box (object_setup has the why)."""
    if method not in ("GET", "POST"):
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not object_setup.waiting(_data_dir()):
        inner = """<div class="panel"><h1>Set up your server</h1>
<p>This server is already set up.</p>
<p class="links"><a href="/login">Sign in</a></p></div>"""
        await _send_auth_page(send, "Set up your server", inner, status=404)
        return
    if not _env_enabled(PASSWORD_LOGIN_ENV):
        inner = f"""<div class="panel"><h1>Set up your server</h1>
<p class="error">Setup makes a password login, and password login is off here. Set {html.escape(PASSWORD_LOGIN_ENV)}=true and restart the server.</p></div>"""
        await _send_auth_page(send, "Set up your server", inner, status=409)
        return
    if method == "GET":
        await _send_setup_page(send)
        return

    form = _parse_form_body(body, headers)
    if form is None or not _same_origin_form(headers):
        await _send_setup_page(send, error="That form couldn't be read. Please try again.", status=400)
        return
    code, email = form.get("code") or "", (form.get("email") or "").strip()
    display_name = form.get("display_name") or ""
    if (_signup_rate_limited(f"setup-ip:{_client_ip(scope, headers)}", SETUP_ATTEMPTS_PER_HOUR_PER_IP)
            or _signup_rate_limited("setup-all", SETUP_ATTEMPTS_PER_HOUR)):
        await _send_setup_page(send, error="Too many tries. Wait an hour and try again.", code=code,
                               email=email, display_name=display_name, status=429)
        return
    try:
        user = object_setup.complete(code, email, form.get("password"), display_name, base_dir=_data_dir())
    except object_setup.SetupError as exc:
        await _send_setup_page(send, error=str(exc), code=code, email=email, display_name=display_name, status=400)
        return
    except object_credentials.SessionRevocationError as exc:
        # complete() took the password back and returned the code: nothing was made
        _append_ops_auth_event("setup_sessions_not_ended", identifier=email, user_id=exc.user_id, method="setup_form",
                               label="setup undone; ending sessions under the new admin's id failed")
        await _send_setup_page(send, error="Something went wrong and nothing was set up. Your setup code still "
                               "works: try again, and if it keeps failing tell the person who runs this server.",
                               email=email, display_name=display_name, status=500)
        return
    if user is None:
        _append_ops_auth_event("setup_refused", identifier=email, method="setup_form")
        await asyncio.sleep(PASSWORD_LOGIN_FAILURE_DELAY_SECONDS)
        await _send_setup_page(send, error="That setup code isn't right.", email=email,
                               display_name=display_name, status=400)
        return
    _append_ops_auth_event("setup_completed", identifier=email, user_id=user["user_id"], method="setup_form")
    try:
        result = object_identity.create_session(
            {"user_id": user["user_id"], "label": "setup"}, base_dir=_data_dir(), require_known_user=True)
    except ValueError:
        await _send_redirect(send, http_api_contract.LOGIN_PATH)
        return
    await _send_redirect(
        send,
        _landing_path(),
        extra_headers=[_session_cookie_header(result["token"], max_age=object_identity.DEFAULT_SESSION_TTL_SECONDS)],
    )


async def _send_link_problem_page(
    send, title: str, message: str, retry_path: str, retry_label: str, *, also: tuple[str, str] | None = None
) -> None:
    also_link = f' <a href="{html.escape(also[0], quote=True)}">{html.escape(also[1])}</a>' if also else ""
    inner = f"""<div class="panel"><h1>{html.escape(title)}</h1>
<p class="error">{html.escape(message)}</p>
<p class="links"><a href="{html.escape(retry_path, quote=True)}">{html.escape(retry_label)}</a>{also_link}</p></div>"""
    await _send_auth_page(send, title, inner, status=400)


async def _send_confirm_page(send, token: str, *, error: str | None = None, display_name: str = "", status: int = 200) -> None:
    inner = f"""<form method="post" action="{html.escape(http_api_contract.VERIFY_EMAIL_PATH, quote=True)}">
<h1>Confirm your email</h1>
{_message_block(error)}
<p>One more step: choose a password to finish creating your account.</p>
<input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<label for="display_name">Name <small>(optional)</small></label>
<input id="display_name" name="display_name" type="text" autocomplete="name" maxlength="{object_signup.MAX_DISPLAY_NAME_LENGTH}" value="{html.escape(display_name, quote=True)}">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="new-password" minlength="{object_credentials.MIN_PASSWORD_LENGTH}" required autofocus>
<button type="submit">Confirm my email</button>
</form>"""
    await _send_auth_page(send, "Confirm your email", inner, status=status)


async def _send_confirm_link_problem(send, message: str) -> None:
    await _send_link_problem_page(
        send, "Confirm your email", message,
        http_api_contract.SIGNUP_PATH, "Sign up again for a new link",
        also=(http_api_contract.LOGIN_PATH, "Sign in"),
    )


async def _handle_verify_email(send, method: str, query: dict[str, str], body: bytes, headers: dict[str, str]) -> None:
    expired = "This link has expired or was already used. If you haven't finished creating your account, sign up again and we'll send a new link."
    if method == "GET":
        # the link only shows the form: mail scanners open links on their own,
        # and must not use the token up (or sign anyone in)
        token = query.get("token") or ""
        if object_signup.peek_token(token, object_signup.VERIFY_EMAIL, base_dir=_data_dir()) is None:
            await _send_confirm_link_problem(send, expired)
            return
        await _send_confirm_page(send, token)
        return
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    form = _parse_form_body(body, headers)
    if form is None or not _same_origin_form(headers):
        await _send_confirm_link_problem(send, "That form couldn't be read. Open the link from the email again.")
        return
    token = form.get("token") or ""
    try:
        user = object_signup.confirm_signup(token, form.get("password"), form.get("display_name"), base_dir=_data_dir())
    except object_signup.SignupError as exc:
        await _send_confirm_page(send, token, error=str(exc), display_name=form.get("display_name") or "", status=400)
        return
    except object_credentials.SessionRevocationError as exc:
        # A pending user has no session that works, but the sessions file
        # could not be written: report it, never a silent half-done signup.
        _append_ops_auth_event("password_set_sessions_not_ended", user_id=exc.user_id, method="verify_link",
                               label="signup password set; revoking the user's sessions failed")
        inner = """<div class="panel"><h1>Confirm your email</h1>
<p class="error">Something went wrong finishing your sign-up. Tell the person who runs this server.</p>
<p class="links"><a href="/login">Sign in</a></p></div>"""
        await _send_auth_page(send, "Confirm your email", inner, status=500)
        return
    if user is None:
        await _send_confirm_link_problem(send, expired)
        return
    _append_ops_auth_event("email_verified", identifier=user.get("email"), user_id=user["user_id"], method="verify_link")
    try:
        result = object_identity.create_session(
            {"user_id": user["user_id"], "label": "email verified"},
            base_dir=_data_dir(),
            require_known_user=True,
        )
    except object_identity.AccountUnusableError as exc:
        _log_account_unusable(exc, "verify_link")
        await _send_redirect(send, f"{http_api_contract.LOGIN_PATH}?error=account")
        return
    except ValueError:
        await _send_redirect(send, f"{http_api_contract.LOGIN_PATH}?verified=1")
        return
    _append_ops_auth_event("session_minted", identifier=user.get("email"), user_id=user["user_id"], method="verify_link", label="email verified")
    await _send_redirect(
        send,
        _landing_path(),
        extra_headers=[_session_cookie_header(result["token"], max_age=object_identity.DEFAULT_SESSION_TTL_SECONDS)],
    )


async def _send_reset_request_page(send, *, error: str | None = None, email: str = "", status: int = 200) -> None:
    inner = f"""<form method="post" action="{html.escape(http_api_contract.PASSWORD_RESET_PATH, quote=True)}">
<h1>Reset your password</h1>
{_message_block(error)}
<p>Enter your account's email address and we'll send you a link to choose a new password.</p>
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="email" required autofocus value="{html.escape(email, quote=True)}">
<button type="submit">Send the link</button>
<p class="links"><a href="{html.escape(http_api_contract.LOGIN_PATH, quote=True)}">Back to sign in</a></p>
</form>"""
    await _send_auth_page(send, "Reset your password", inner, status=status)


async def _handle_password_reset(scope, send, method: str, query: dict[str, str], body: bytes, headers: dict[str, str]) -> None:
    if method not in ("GET", "POST"):
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not _password_reset_available():
        inner = """<div class="panel"><h1>Reset your password</h1>
<p>Passwords can't be reset by email on this server. Ask the person who runs it.</p>
<p class="links"><a href="/login">Sign in</a></p></div>"""
        await _send_auth_page(send, "Reset your password", inner, status=403)
        return
    if method == "GET":
        if query.get("sent"):
            await _send_check_email_page(
                send,
                "Check your email",
                "If that address has an account here, we've sent it a link to choose a new password. The link works for an hour.",
            )
            return
        await _send_reset_request_page(send)
        return

    form = _parse_form_body(body, headers)
    if form is None or not _same_origin_form(headers):
        await _send_reset_request_page(send, error="That form couldn't be read. Please try again.", status=400)
        return
    email = (form.get("email") or "").strip()
    if _signup_rate_limited(f"reset-ip:{_client_ip(scope, headers)}", RESET_ATTEMPTS_PER_HOUR_PER_IP):
        await _send_reset_request_page(send, error="Too many requests from here. Try again in an hour.", email=email, status=429)
        return
    try:
        object_signup.normalize_email(email)
    except object_signup.SignupError as exc:
        await _send_reset_request_page(send, error=str(exc), email=email, status=400)
        return

    user = object_signup.reset_candidate(email, base_dir=_data_dir())
    _append_ops_auth_event("password_reset_requested", identifier=email, user_id=user["user_id"] if user else None, method="reset_form")
    # The same answer, after the same work, whether or not the address may have a link: an address with
    # none uses up its hourly allowance, makes a token, hashes it and rewrites the token file like any other
    # (issue_decoy_token stores nothing), and the email is written out. Only queueing it differs, and that
    # happens after the answer has gone, so it can't be timed, and a failure there can't change the answer.
    message = None
    if not _email_address_rate_limited(email):
        if user is not None:
            token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=_data_dir())
        else:
            token = object_signup.issue_decoy_token(object_signup.PASSWORD_RESET, base_dir=_data_dir())
        message = object_signup.reset_email(object_signup.public_url() or "", token)
    await _send_redirect(send, f"{http_api_contract.PASSWORD_RESET_PATH}?sent=1")
    if user is not None and message is not None:
        try:
            object_signup.send(user["email"], message, base_dir=_data_dir())
        except Exception as exc:  # noqa: BLE001 -- the answer is sent; say what went wrong where the operator looks
            _LOG.warning("password reset email for user %s could not be queued: %s", user["user_id"], exc)
            _append_ops_auth_event("password_reset_mail_failed", identifier=email, user_id=user["user_id"],
                                   method="reset_form", label=f"{exc.__class__.__name__}: {exc}"[:200])


async def _send_new_password_page(send, token: str, *, error: str | None = None, status: int = 200) -> None:
    inner = f"""<form method="post" action="{html.escape(http_api_contract.PASSWORD_RESET_CONFIRM_PATH, quote=True)}">
<h1>Choose a new password</h1>
{_message_block(error)}
<input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<label for="password">New password</label>
<input id="password" name="password" type="password" autocomplete="new-password" minlength="{object_credentials.MIN_PASSWORD_LENGTH}" required autofocus>
<button type="submit">Save the new password</button>
<p>You'll be signed out everywhere else.</p>
</form>"""
    await _send_auth_page(send, "Choose a new password", inner, status=status)


async def _handle_password_reset_confirm(send, method: str, query: dict[str, str], body: bytes, headers: dict[str, str]) -> None:
    expired = "This link has expired or was already used. Ask for a new one."
    if method == "GET":
        token = query.get("token") or ""
        if object_signup.peek_token(token, object_signup.PASSWORD_RESET, base_dir=_data_dir()) is None:
            await _send_link_problem_page(send, "Choose a new password", expired, http_api_contract.PASSWORD_RESET_PATH, "Send a new link")
            return
        await _send_new_password_page(send, token)
        return
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    form = _parse_form_body(body, headers)
    if form is None or not _same_origin_form(headers):
        await _send_link_problem_page(send, "Choose a new password", "That form couldn't be read. Open the link from the email again.", http_api_contract.PASSWORD_RESET_PATH, "Send a new link")
        return
    token = form.get("token") or ""
    try:
        user = object_signup.reset_password(token, form.get("password"), base_dir=_data_dir())
    except object_signup.SignupError as exc:
        await _send_new_password_page(send, token, error=str(exc), status=400)
        return
    except object_credentials.SessionRevocationError as exc:
        # The new password is saved; the old sessions could not be ended.
        # Say so plainly (and log it) rather than "done" or a bare 500.
        _append_ops_auth_event("password_reset_sessions_not_ended", user_id=exc.user_id, method="reset_link",
                               label="password reset; revoking the user's sessions failed")
        inner = """<div class="panel"><h1>Choose a new password</h1>
<p class="error">Your new password is saved, but we couldn't sign you out of your other sessions.
Anyone signed in with your old password may still be signed in. Tell the person who runs this server.</p>
<p class="links"><a href="/login">Sign in</a></p></div>"""
        await _send_auth_page(send, "Choose a new password", inner, status=500)
        return
    if user is None:
        await _send_link_problem_page(send, "Choose a new password", expired, http_api_contract.PASSWORD_RESET_PATH, "Send a new link")
        return
    _append_ops_auth_event("password_reset", identifier=user.get("email"), user_id=user["user_id"], method="reset_link")
    await _send_redirect(
        send,
        f"{http_api_contract.LOGIN_PATH}?reset=1",
        extra_headers=[_session_cookie_header("", max_age=0)],
    )


async def _handle_logout(send, method: str, headers: dict[str, str]) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    session = _current_identity_session(headers)
    if session is not None:
        try:
            object_identity.revoke_session(session.session_id, base_dir=_data_dir())
        except (OSError, ValueError, LookupError):
            pass
        _append_ops_auth_event("logout", user_id=session.user_id)

    await _send_redirect(
        send,
        http_api_contract.LOGIN_PATH,
        extra_headers=[_session_cookie_header("", max_age=0)],
    )


def _parse_form_body(body: bytes, headers: dict[str, str]) -> dict[str, str] | None:
    content_type = headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type and content_type != "application/x-www-form-urlencoded":
        return None
    try:
        pairs = urllib.parse.parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError):
        return None
    return {name: value for name, value in pairs}


def _safe_next_path(value: str | None) -> str:
    candidate = (value or "").strip()
    if (
        not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or any(ord(char) < 32 for char in candidate)
    ):
        return "/"
    return candidate


def _landing_path() -> str:
    """Where a browser goes after confirming an email address: the site's own page for new accounts
    (DBBASIC_AUTH_LANDING_PATH, a local path), else the homepage."""
    return _safe_next_path(os.environ.get(LANDING_PATH_ENV))


def _session_cookie_header(token: str, *, max_age: int) -> tuple[str, str]:
    attributes = [
        f"{SESSION_COOKIE_NAME}={token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={max_age}",
    ]
    if _cookie_secure_enabled():
        attributes.append("Secure")
    return ("set-cookie", "; ".join(attributes))


def _cookie_secure_enabled() -> bool:
    value = os.environ.get(COOKIE_SECURE_ENV, "").strip().lower()
    if not value:
        return True
    return value in TRUE_VALUES


async def _send_redirect(
    send,
    location: str,
    *,
    extra_headers: list[tuple[str, str]] | None = None,
) -> None:
    headers = [
        ("location", location),
        ("content-type", "text/html; charset=utf-8"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    body = f'<a href="{html.escape(location, quote=True)}">Continue</a>'.encode("utf-8")
    await _send_response(send, status=303, headers=headers, body=body)


_AUTH_PAGE_STYLE = """
body { font-family: system-ui, sans-serif; background: #f5f5f4; margin: 0;
       display: flex; min-height: 100vh; align-items: center; justify-content: center; }
form, .panel { background: #fff; border: 1px solid #d6d3d1; border-radius: 8px;
        padding: 2rem; width: 20rem; max-width: calc(100vw - 2rem); box-sizing: border-box; }
h1 { font-size: 1.1rem; margin: 0 0 1rem; }
label { display: block; font-size: 0.85rem; margin: 0.75rem 0 0.25rem; }
input { width: 100%; box-sizing: border-box; padding: 0.5rem; font-size: 1rem;
         border: 1px solid #d6d3d1; border-radius: 4px; }
button { margin-top: 1.25rem; width: 100%; padding: 0.6rem; border: 0; font-size: 1rem;
          border-radius: 4px; background: #1c1917; color: #fff; cursor: pointer; }
p { font-size: 0.9rem; line-height: 1.4; }
.error { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b;
          border-radius: 4px; padding: 0.5rem; font-size: 0.85rem; }
.notice { background: #f0fdf4; border: 1px solid #bbf7d0; color: #166534;
          border-radius: 4px; padding: 0.5rem; font-size: 0.85rem; }
.links { margin: 1rem 0 0; font-size: 0.85rem; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0.5rem 1rem; }
.links a { white-space: nowrap; }
a { color: #1c1917; }
"""


def _auth_page_html(title: str, inner: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="strict-origin">
<title>{html.escape(title)}</title>
<style>{_AUTH_PAGE_STYLE}</style>
</head>
<body>
{inner}
</body>
</html>"""


async def _send_auth_page(send, title: str, inner: str, *, status: int = 200) -> None:
    await _send_response(
        send,
        status=status,
        headers=[
            ("content-type", "text/html; charset=utf-8"),
            ("cache-control", "no-store"),
        ],
        body=_auth_page_html(title, inner).encode("utf-8"),
    )


def _message_block(error: str | None = None, notice: str | None = None) -> str:
    if error:
        return f'<p class="error">{html.escape(error)}</p>'
    if notice:
        return f'<p class="notice">{html.escape(notice)}</p>'
    return ""


async def _send_login_page(
    send,
    *,
    error: str | None = None,
    notice: str | None = None,
    next_path: str = "/",
    status: int = 200,
) -> None:
    links = []
    if _signup_available():
        links.append(f'<a href="{html.escape(http_api_contract.SIGNUP_PATH, quote=True)}">Create an account</a>')
    if _password_reset_available():
        links.append(f'<a href="{html.escape(http_api_contract.PASSWORD_RESET_PATH, quote=True)}">Forgot your password?</a>')
    links_block = f'<p class="links">{" ".join(links)}</p>' if links else ""
    if _signup_available():
        links_block += "<p>Just signed up? Open the link we emailed you: you choose your password there.</p>"
    inner = f"""<form method="post" action="{html.escape(http_api_contract.LOGIN_PATH, quote=True)}">
<h1>Sign in</h1>
{_message_block(error, notice)}
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required autofocus>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
<button type="submit">Sign in</button>
{links_block}
</form>"""
    await _send_auth_page(send, "Sign in", inner, status=status)


def _password_login_user(login: Mapping[str, Any]) -> dict[str, Any] | None:
    if login["user_id"] is not None:
        if not isinstance(login["user_id"], str):
            return None
        try:
            user = object_identity.get_user(login["user_id"], base_dir=_data_dir())
        except (ValueError, LookupError):
            return None
        return user if user.get("status") == "active" else None

    email = login["email"]
    if not isinstance(email, str) or not email.strip():
        return None
    try:
        matches = object_identity.find_users_by_address(
            email, statuses=(object_identity.ACTIVE_STATUS,), base_dir=_data_dir())
    except ValueError:
        return None
    if len(matches) != 1:
        return None
    return matches[0]


async def _send_rate_limit_if_needed(
    scope: dict[str, Any],
    headers: dict[str, str],
    send,
) -> bool:
    limit = _rate_limit_requests()
    if limit <= 0:
        return False

    # This is the GLOBAL per-request DoS limiter, so it stays fail-open on
    # storage failure (fail_closed=False): a broken ratelimit dir must not
    # take the whole site down. But the degradation is no longer silent --
    # check_rate_limit flags it and we log it, because an invisibly-degraded
    # limiter is a security hole. Public-write surfaces get their own check
    # with fail_closed=True (see object_rate_limit.check_rate_limit).
    result = object_rate_limit.check_rate_limit(
        directory=_rate_limit_dir(),
        identity=_rate_limit_identity(scope, headers),
        limit=limit,
        window_seconds=_rate_limit_window_seconds(),
    )

    if result.degraded:
        try:
            object_logs.append_object_log(
                "object_rate_limit",
                "WARNING",
                "rate limiter degraded (storage unavailable); "
                f"failing {'open' if result.allowed else 'closed'} for this request",
                base_dir=_data_dir(),
            )
        except Exception:
            pass

    if result.allowed:
        return False

    await _send_rate_limit_error(send, result)
    return True


def _health_payload(*, include_metrics: bool) -> dict[str, Any]:
    metrics = _metrics.snapshot()
    storage_check = _storage_check()
    status = "ok" if storage_check["status"] == "ok" else "degraded"
    payload: dict[str, Any] = {
        "status": status,
        "timestamp": _utc_timestamp(),
        "version": _package_version(),
        "station_id": _station_id(),
        "pid": os.getpid(),
        "threads": _thread_count(),
        "uptime": metrics["uptime_human"],
        "uptime_seconds": metrics["uptime_seconds"],
        "requests": metrics["total_requests"],
        "errors": metrics["total_errors"],
        "rps": metrics["requests_per_second"],
        "error_rate": metrics["error_rate"],
        "response_time_ms": metrics["response_time_ms"],
        "objects": {
            "count": _object_count(),
        },
        "capacity": {
            "requests": _request_limiter.snapshot(_max_concurrent_requests()),
            "object_executions": _execution_limiter.snapshot(_max_concurrent_executions()),
            "user_object_executions": {
                "max_per_user": _max_concurrent_executions_per_user(),
                "in_flight_by_user": _user_execution_limiter.snapshot(),
            },
        },
        "config": {
            "source_writes_enabled": _env_enabled(SOURCE_WRITES_ENV),
            "file_writes_enabled": _env_enabled(FILE_WRITES_ENV),
            "max_request_bytes": _max_request_bytes(),
            "max_object_file_bytes": _max_object_file_bytes(),
            "max_concurrent_requests": _max_concurrent_requests(),
            "max_concurrent_executions": _max_concurrent_executions(),
            "rate_limit_requests": _rate_limit_requests(),
            "rate_limit_window_seconds": _rate_limit_window_seconds(),
            "rate_limit_trust_proxy_headers": _env_enabled(RATE_LIMIT_TRUST_PROXY_HEADERS_ENV),
            "object_timeout_seconds": _object_timeout_seconds(),
            "trusted_in_process_objects": sorted(_trusted_in_process_object_ids()),
            "permission_enforcement_enabled": _permission_enforcement_enabled(),
            "permission_enforcement_requested": _permission_enforcement_requested(),
            "permission_enforcement_blocked": _permission_enforcement_blocked(),
            "permission_allow_unready_enforcement": _permission_unready_enforcement_allowed(),
            "permission_audit_enabled": _permission_audit_enabled(),
            "permission_mode": _permission_mode(),
            "permission_trust_headers": _env_enabled(PERMISSION_TRUST_HEADERS_ENV),
            "require_known_identity_users": _env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            "event_keep_count": _event_keep_count(),
            "event_keep_seconds": _event_keep_seconds(),
        },
        "checks": {
            "storage": storage_check,
        },
        "system": _system_snapshot(),
    }

    if include_metrics:
        payload["metrics"] = metrics

    return payload


async def _handle_admin_status(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin status requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        payload = _admin_status_payload()
    except object_packages.InvalidPackageManifestError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not build admin status: {exc}"},
            status=500,
        )
        return

    status_code = 503 if payload["status"] == "degraded" else 200
    await _send_json(send, payload, status=status_code)


async def _handle_admin_storage(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    """GET /admin/storage: compaction-observability stats for every
    append-mode collection (docs/storage-modes.md "Compaction").

    Must stay fast regardless of collection size or cache/sidecar state --
    passes allow_fold=False so no single collection's stats call can turn
    this into an O(file) scan; a collection whose cheap sources (warm
    _RECORDS_CACHE, coherent id->offset sidecar) can't answer comes back
    as an "estimated" entry (file_bytes only) instead of triggering a full
    fold. See object_records.append_collection_stats.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin storage requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    append_collections = object_records.list_append_collection_stats(
        base_dir=_data_dir(),
        allow_fold=False,
    )
    await _send_json(
        send,
        {"status": "ok", "append_collections": append_collections},
    )


async def _handle_admin_collection_compact(
    send,
    collection: str,
    headers: dict[str, str],
) -> None:
    """POST /admin/collections/{collection}/compact: run
    object_records.compact_collection under the same gates that protect
    other mutating admin record routes (admin token, then the same
    collection-level write-permission check _record_write_denied_before_
    lookup applies to record create/update/delete -- there is no single
    record here, so the collection-level check is the whole check, same
    as it is for those routes before their own per-record lookup runs).

    404 for an unknown collection, 400 for a collection not currently in
    append storage mode (nothing to compact -- compact_collection itself
    tolerates being called on a classic collection as a no-op, but this
    endpoint reports that as a client error instead of a silent 200, so
    "I asked to compact X" never comes back "ok" for a collection that
    was never compactable to begin with).
    """
    if await _record_write_denied_before_lookup(
        send,
        headers,
        object_permissions.UPDATE,
        collection=collection,
    ):
        return

    try:
        mode_stats = object_records.append_collection_stats(collection, base_dir=_data_dir())
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    if mode_stats is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Collection is not in append storage mode: {collection}",
            },
            status=400,
        )
        return

    started_at = time.perf_counter()
    try:
        summary = object_records.compact_collection(collection, base_dir=_data_dir())
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not compact collection: {exc}"},
            status=500,
        )
        return
    duration_ms = (time.perf_counter() - started_at) * 1000

    await _send_json(
        send,
        {
            "status": "ok",
            "collection": collection,
            **summary,
            "duration_ms": duration_ms,
        },
    )


async def _handle_admin_changes(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin change history requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        limit = _query_int(
            query,
            "limit",
            default=100,
            minimum=1,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        offset = _query_int(
            query,
            "offset",
            default=0,
            minimum=0,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        payload = _admin_changes_payload(query, limit=limit, offset=offset)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (InvalidObjectIdError, object_collections.InvalidCollectionNameError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (object_records.InvalidRecordIdError, object_packages.InvalidPackageIdError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_file_changes.InvalidFileChangeError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not list admin changes: {exc}"},
            status=500,
        )
        return

    await _send_json(send, {"status": "ok", **payload})


async def _handle_admin_objects(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "POST":
        await _handle_objects_post(send, body, headers)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin object listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    await _send_json(send, _list_objects_payload(operator=True))


async def _handle_admin_object(
    send,
    method: str,
    object_id: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "PUT" and query.get("source") == "true":
        await _handle_object_source_put(send, object_id, body, headers)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin object inspection requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in admin inspection"},
            status=400,
        )
        return

    if query.get("source") == "true":
        await _handle_object_source_get(send, object_id)
        return

    if query.get("state") == "true":
        await _handle_object_state_get(send, object_id)
        return

    if query.get("logs") == "true":
        await _handle_object_logs_get(send, object_id, query)
        return

    if query.get("versions") == "true":
        await _handle_object_versions_get(send, object_id, query)
        return

    if "version" in query:
        await _handle_object_version_get(send, object_id, query)
        return

    if query.get("source_changes") == "true":
        await _handle_object_source_changes_get(send, object_id, query)
        return

    if query.get("changes") == "true":
        await _handle_object_changes_get(send, object_id, query)
        return

    if query.get("files") == "true":
        await _handle_object_files_get(send, object_id)
        return

    if "file" in query:
        await _handle_object_file_get(send, object_id, query)
        return

    if query.get("metadata") == "true" or query.get("format") == "json" or not query:
        await _handle_object_metadata_get(send, object_id)
        return

    await _send_json(
        send,
        {
            "status": "error",
            "error": "Unsupported admin object inspection query",
            "allowed_queries": [
                "metadata=true",
                "source=true",
                "state=true",
                "logs=true",
                "versions=true",
                "version=<id>",
                "source_changes=true",
                "changes=true",
                "files=true",
                "file=<name>",
            ],
        },
        status=400,
    )


async def _handle_admin_object_execute(
    send,
    method: str,
    object_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin object execution requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in admin execution"},
            status=400,
        )
        return

    try:
        payload = _parse_json_body(body)
        execute_method = _admin_execute_method(payload)
        execute_payload = _admin_execute_payload(payload)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    permission_action = object_permissions.EXECUTE
    if execute_method == "PUT":
        permission_action = object_permissions.UPDATE
    elif execute_method == "DELETE":
        permission_action = object_permissions.DELETE

    await _execute_object_method(
        send,
        object_id,
        execute_method,
        execute_payload,
        headers,
        permission_action=permission_action,
    )


async def _handle_admin_object_override(
    send,
    method: str,
    object_id: str,
    headers: dict[str, str],
) -> None:
    """Create or remove an override that shadows a package object by id.

    Overrides are the conflict-free customization path (Rule 2 in
    docs/upgrade-and-customization.md): creating an override here copies the
    *current package* source into the override root so execution and source
    reads/writes resolve to the override from now on, while install/upgrade
    logic keeps operating on the pristine package copy (see
    get_base_object_roots()). This endpoint requires DBBASIC_OVERRIDES_DIR to
    be configured; when it is unset the whole override subsystem is inert.
    """
    if method not in ("POST", "DELETE"):
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    # Creating/removing an override mutates what a source read/write and
    # execution resolve to, so it is gated exactly like a direct source
    # write (admin token + DBBASIC_ENABLE_SOURCE_WRITES).
    gate_error = _source_write_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if not validate_object_id(object_id):
        await _send_json(send, {"status": "error", "error": f"Invalid object id: {object_id}"}, status=400)
        return

    if get_override_root() is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Overrides are not enabled; set {object_namespace.OVERRIDES_DIR_ENV}",
            },
            status=400,
        )
        return

    dest = object_namespace.override_path(object_id)
    if dest is None:
        await _send_json(
            send,
            {"status": "error", "error": f"Object id does not support overrides: {object_id}"},
            status=400,
        )
        return

    if method == "POST":
        try:
            source = object_source.get_object_source(object_id, get_base_object_roots())
        except InvalidObjectIdError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_source.ObjectSourceNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return

        if dest.exists():
            await _send_json(
                send,
                {"status": "error", "error": f"Override already exists: {object_id}"},
                status=409,
            )
            return

        _write_bytes_atomic(dest, source.encode("utf-8"))
        await _send_json(
            send,
            {
                "status": "ok",
                "object_id": object_id,
                "override_path": str(dest),
                "created": True,
            },
        )
        return

    # DELETE: remove the override so resolution falls back to the package copy.
    if not dest.is_file():
        await _send_json(
            send,
            {"status": "error", "error": f"No override exists: {object_id}"},
            status=404,
        )
        return

    dest.unlink()
    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "removed": True,
        },
    )


def _write_bytes_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                Path(tmp_name).unlink()
            except FileNotFoundError:
                pass


async def _handle_admin_files(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin file inspection requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    object_id = _optional_query_text(query, "object_id")
    if "file" in query:
        if object_id is None:
            await _send_json(
                send,
                {"status": "error", "error": "Query parameter 'object_id' is required"},
                status=400,
            )
            return
        await _handle_object_file_get(send, object_id, query)
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        if object_id is not None:
            _ensure_object_source_exists(object_id)
        files = object_files.list_all_object_files(
            base_dir=_data_dir(),
            object_id=object_id,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not read object files: {exc}"},
            status=500,
        )
        return

    page = files[offset : offset + limit]
    await _send_json(
        send,
        {
            "status": "ok",
            "files": page,
            "count": len(page),
            "total": len(files),
        },
    )


async def _handle_admin_object_files(
    send,
    method: str,
    object_id: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method not in {"GET", "POST", "PUT", "DELETE"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in admin inspection"},
            status=400,
        )
        return

    if method in {"POST", "PUT", "DELETE"}:
        await _handle_admin_object_file_write(send, method, object_id, query, body, headers)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin file inspection requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if "file" in query:
        await _handle_object_file_get(send, object_id, query)
        return

    await _handle_object_files_get(send, object_id)


async def _handle_admin_object_file_write(
    send,
    method: str,
    object_id: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _file_write_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.FILES,
        object_id=object_id,
        method=method,
    ):
        return

    try:
        _ensure_object_source_exists(object_id)
        if method in {"POST", "PUT"}:
            filename, content = _file_write_payload(body)
            metadata = object_files.write_object_file(
                object_id,
                filename,
                content,
                base_dir=_data_dir(),
                overwrite=method == "PUT",
                max_bytes=_max_object_file_bytes(),
            )
            operation = "created" if method == "POST" else "updated"
            status_code = 201 if method == "POST" else 200
        else:
            filename = _file_delete_filename(query, body)
            metadata = object_files.delete_object_file(
                object_id,
                filename,
                base_dir=_data_dir(),
            )
            operation = "deleted"
            status_code = 200
    except object_files.ObjectFileTooLargeError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=413)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_files.InvalidObjectFilenameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_files.ObjectFileExistsError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=409)
        return
    except object_files.ObjectFileNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not write object file: {exc}"},
            status=500,
        )
        return

    correlation_id = object_correlation.current_correlation_id()
    _append_file_log(object_id, operation=operation, metadata=metadata, method=method)
    change = _append_file_change_log(
        object_id,
        operation=operation,
        metadata=metadata,
        method=method,
        actor=_record_change_actor(headers),
        correlation_id=correlation_id,
    )
    payload = {
        "status": "ok",
        "message": f"File {operation}: {metadata['name']}",
        "object_id": object_id,
        "operation": operation,
        "file": {"object_id": object_id, **metadata},
        "correlation_id": correlation_id,
    }
    if change is not None:
        payload["change"] = change

    await _send_json(send, payload, status=status_code)


async def _handle_admin_reconciles(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Reconcile listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    reconciles = object_reconciles.list_reconciles(
        base_dir=_data_dir(),
        status=_optional_query_text(query, "status"),
        package=_optional_query_text(query, "package"),
    )
    await _send_json(
        send,
        {
            "status": "ok",
            "reconciles": reconciles,
            "count": len(reconciles),
        },
    )


async def _handle_admin_reconcile(
    send,
    method: str,
    reconcile_id: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Reconcile detail requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if not object_reconciles.validate_reconcile_id(reconcile_id):
        await _send_json(send, {"status": "error", "error": f"Invalid reconcile id: {reconcile_id}"}, status=400)
        return

    reconcile = object_reconciles.get_reconcile(reconcile_id, base_dir=_data_dir())
    if reconcile is None:
        await _send_json(send, {"status": "error", "error": f"Reconcile not found: {reconcile_id}"}, status=404)
        return

    await _send_json(send, {"status": "ok", "reconcile": reconcile})


async def _handle_admin_reconcile_resolve(
    send,
    method: str,
    reconcile_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Reconcile resolution requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    # Resolving "take theirs" can write to live object source, so it needs the
    # same gate as any other source write, in addition to the admin gate above.
    gate_error = _source_write_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if not object_reconciles.validate_reconcile_id(reconcile_id):
        await _send_json(send, {"status": "error", "error": f"Invalid reconcile id: {reconcile_id}"}, status=400)
        return

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    choice = payload.get("choice")
    if not isinstance(choice, str) or choice not in object_reconciles.RECONCILE_CHOICES:
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Request JSON field 'choice' must be one of: "
                + ", ".join(object_reconciles.RECONCILE_CHOICES),
            },
            status=400,
        )
        return

    try:
        reconcile = object_reconciles.resolve_reconcile(
            reconcile_id,
            choice,
            base_dir=_data_dir(),
            object_roots=get_base_object_roots(),
            resolved_at=_utc_timestamp(),
        )
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except (InvalidObjectIdError, object_schemas.InvalidSchemaNameError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", "reconcile": reconcile})


async def _handle_admin_collections(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin collection listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    await _handle_collections(send, method, headers)


async def _handle_admin_collection(
    send,
    method: str,
    collection_tail: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    parts = collection_tail.split("/")

    if method == "POST" and len(parts) == 2 and parts[1] == "records":
        await _handle_collection_record_create(send, parts[0], body, headers)
        return

    if method == "PUT" and len(parts) == 3 and parts[1] == "records":
        await _handle_collection_record_update(send, parts[0], parts[2], body, headers)
        return

    if method == "DELETE" and len(parts) == 3 and parts[1] == "records":
        await _handle_collection_record_delete(send, parts[0], parts[2], headers)
        return

    if method == "POST" and len(parts) == 2 and parts[1] == "compact":
        await _handle_admin_collection_compact(send, parts[0], headers)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin collection inspection requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if len(parts) == 2 and parts[1] == "changes":
        await _handle_collection_changes(send, method, parts[0], query, headers)
        return

    if len(parts) == 2 and parts[1] == "records":
        await _handle_collection_records_get(send, parts[0], query, headers)
        return

    if len(parts) == 4 and parts[1] == "records" and parts[3] == "changes":
        await _handle_collection_record_changes(send, method, parts[0], parts[2], query, headers)
        return

    if len(parts) == 3 and parts[1] == "records":
        await _handle_collection_record_get(send, parts[0], parts[2], headers)
        return

    if len(parts) == 1:
        await _handle_collection_get(send, method, collection_tail, headers)
        return

    await _send_json(
        send,
        {
            "status": "error",
            "error": "Unsupported admin collection inspection path",
            "allowed_paths": [
                "/admin/collections/{collection}",
                "/admin/collections/{collection}/records",
                "/admin/collections/{collection}/records/{record_id}",
                "/admin/collections/{collection}/changes",
                "/admin/collections/{collection}/records/{record_id}/changes",
                "/admin/collections/{collection}/compact",
            ],
        },
        status=400,
    )


async def _handle_admin_schemas(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin schema listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    await _handle_schemas(send, method, headers)


async def _handle_admin_schema(
    send,
    method: str,
    schema: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "PUT":
        await _handle_schema_put(send, schema, body, headers)
        return

    if method == "POST":
        await _handle_schema_post(send, schema, body, headers)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Admin schema inspection requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    supported_schema_keys = {"format", "limit", "version", "versions"}
    only_format = set(query).issubset({"format"})
    supported = set(query).issubset(supported_schema_keys) and (
        not query or only_format or query.get("versions") == "true" or "version" in query
    )
    if not supported:
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Unsupported admin schema inspection query",
                "allowed_queries": ["versions=true", "version=<id>"],
            },
            status=400,
        )
        return

    await _handle_schema(send, method, schema, query, b"", headers)


async def _handle_admin_identity_accounts(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_accounts(send, method, b"", headers)


async def _handle_admin_identity_account(
    send,
    method: str,
    account_id: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_account(send, method, account_id, headers)


async def _handle_admin_identity_users(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_users(send, method, query, b"", headers)


async def _handle_admin_identity_user(
    send,
    method: str,
    user_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if user_id.endswith("/password") and method in {"POST", "DELETE"}:
        await _handle_identity_user(send, method, user_id, body, headers)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_user(send, method, user_id, b"", headers)


async def _handle_admin_identity_sessions(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_sessions(send, method, b"", headers)


async def _handle_admin_identity_session(
    send,
    method: str,
    session_id: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_identity_session(send, method, session_id, headers)


class DnsNamesUnreadable(Exception):
    """dns_names could not be read (missing collection, damaged file, OSError,
    or two rows for one fqdn). Every caller refuses: fail closed. Deliberately
    not an OSError/ValueError, so nothing reads it as "no credential"."""


def _device_name_ownership_dns() -> bool:
    """Is DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names? Off for an empty or an
    explicit off value. Any other value is read as ON (fail closed: a typo
    must not silently bring first-issuer back); startup also refuses it
    (_device_name_ownership_setting_refusal)."""
    value = os.environ.get(DEVICE_NAME_OWNERSHIP_ENV, "").strip().lower()
    return value not in _DEVICE_NAME_OWNERSHIP_OFF


def _device_name_ownership_setting_refusal() -> str | None:
    value = os.environ.get(DEVICE_NAME_OWNERSHIP_ENV, "").strip().lower()
    if value in _DEVICE_NAME_OWNERSHIP_OFF or value == DEVICE_NAME_OWNERSHIP_DNS_NAMES:
        return None
    return (
        f"{DEVICE_NAME_OWNERSHIP_ENV}={value!r} is not understood: use "
        f"'{DEVICE_NAME_OWNERSHIP_DNS_NAMES}' or leave it unset."
    )


_OWNER_COLUMN_ABSENT = "\x00owner_column_absent"


def _dns_names_row(name: str) -> dict[str, str] | None:
    """The dns_names row for the (already normalised) fqdn, None when there
    is none. One indexed read through the normal records path
    (object_records.read_collection_records_where): the records cache is
    validated against the file's stat signature on every call and any write
    replaces the entry, so there is no cache here to invalidate and a
    deletion or owner change is seen on the very next call. DnsNamesUnreadable
    when the collection cannot be read or holds two rows for the name."""
    try:
        rows = object_records.read_collection_records_where(
            DNS_NAMES_COLLECTION, "fqdn", name, base_dir=_data_dir()
        )
    except Exception as exc:  # noqa: BLE001 - every failure is a refusal
        raise DnsNamesUnreadable(type(exc).__name__) from exc
    if len(rows) > 1:
        raise DnsNamesUnreadable("duplicate fqdn")
    if rows:
        row = dict(rows[0])
        if not row.get("id"):
            raise DnsNamesUnreadable("row lacks id")
        if "owner_id" not in row:
            # A records file only has the columns some row has used, so no
            # owner_id column means no name has an owner yet: every owner is
            # empty. Marked, so this is never evidence for revoking a token a
            # user issued (_device_token_may_authenticate refuses instead).
            row["owner_id"] = ""
            row[_OWNER_COLUMN_ABSENT] = "1"
        return row
    # "No such row" is the answer that revokes tokens and cannot be undone,
    # so it is given only from a positive, healthy read.
    return _require_healthy_dns_names()


def _require_healthy_dns_names() -> None:
    """Return None when the dns_names file is positively healthy; raise
    DnsNamesUnreadable otherwise. object_records reads a missing file as an
    empty collection, an unbalanced quote swallows every later row, and a
    file without the fqdn or owner_id column simply matches nothing: each
    looks exactly like "the row is gone". Checked: the records file exists,
    its header has fqdn and owner_id, the quote count is even, and (classic
    files without quoted fields) the line count matches the row count."""
    try:
        base = _data_dir()
        path = object_records.collection_records_file(DNS_NAMES_COLLECTION, base_dir=base)
        if not path.is_file():
            raise DnsNamesUnreadable("records file missing")
        fields = object_records.stored_field_names(DNS_NAMES_COLLECTION, base_dir=base)
        if "fqdn" not in fields:
            raise DnsNamesUnreadable("fqdn column missing")
        # No owner_id column is normal (no row has an owner yet), not damage.
        text = path.read_text(encoding="utf-8")
        if text.count('"') % 2:
            raise DnsNamesUnreadable("unbalanced quote")
        if '"' not in text and not text.startswith("_op\t"):
            lines = [line for line in text.split("\n") if line.strip()]
            records = object_records.read_collection_records(DNS_NAMES_COLLECTION, base_dir=base)
            if len(lines) - 1 != len(records):
                raise DnsNamesUnreadable("row count does not match the file")
    except DnsNamesUnreadable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DnsNamesUnreadable(type(exc).__name__) from exc
    return None


def _note_dns_names_unreadable(exc: BaseException, where: str) -> None:
    """Ops event for a refusal because dns_names could not be read: the
    exception CLASS only (no path, no text). One a minute per place."""
    now = time.monotonic()
    with _DEVICE_TOKEN_RATE_LOGGED_LOCK:
        last = _DNS_NAMES_UNREADABLE_LOGGED.get(where)
        if last is not None and now - last < DNS_NAMES_UNREADABLE_LOG_SECONDS:
            return
        _DNS_NAMES_UNREADABLE_LOGGED[where] = now
    _append_ops_auth_event(
        DNS_NAMES_UNREADABLE_EVENT, identifier=where, method="device_token",
        label=f"error={str(exc)[:40]}",
    )


def _may_manage_device_name(
    user_id: str | None, owner_user_id: str | None, name: str | None = None, *, action: str = "issue"
) -> bool:
    """May this caller issue for, list or revoke a device name? The one
    decision for management (authentication is _device_token_may_authenticate).

    `user_id` is the signed-in user, None for the admin gate. `owner_user_id`
    is the token store's owner of the name: None for a name no token was ever
    issued for, "" for one the admin token issued.

    Default: a user owns a name they were the first to issue a token for, so
    they may claim an unissued name and manage their own; the admin manages
    every name.

    With DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names the token store's owner is
    ignored: the dns_names row for `name` (normalised) decides. A user may act
    only when a row exists whose owner_id is non-empty and equals their user
    id. The admin may revoke and list any name, but ISSUING needs a row.
    Raises DnsNamesUnreadable when the row cannot be read; callers refuse.
    """
    if not _device_name_ownership_dns():
        return user_id is None or owner_user_id is None or owner_user_id == user_id
    if not isinstance(name, str):
        return False
    row = _dns_names_row(name)
    if user_id is None:
        return action != "issue" or row is not None
    if row is None:
        return False
    owner = row.get("owner_id") or ""
    return bool(owner) and bool(user_id) and owner == user_id


def _device_token_may_authenticate(check: object_device_tokens.DeviceTokenCheck) -> str | None:
    """Sibling of _may_manage_device_name for authentication: None when a
    good device token may authenticate, else the reason it may not
    (`dns_names_row_gone`, `dns_names_owner_changed`). Off by default (always
    None). With dns_names ownership the row for the token's name must still
    exist; for a token a user issued its owner_id must also still equal that
    user. An admin-issued token (owner "") needs only the row, so it keeps
    working if the admin later assigns an owner. DnsNamesUnreadable when the
    row cannot be read; the caller refuses and does NOT revoke."""
    if not _device_name_ownership_dns():
        return None
    row = _dns_names_row(check.name or "")
    if row is None:
        return "dns_names_row_gone"
    if check.dns_row_id and row.get("id") != check.dns_row_id:
        return "dns_names_row_gone"  # deleted and recreated: not the same name
    if check.owner_user_id and (row.get("owner_id") or "") != check.owner_user_id:
        if row.get(_OWNER_COLUMN_ABSENT):
            # A user-issued token means some row once had an owner, so the
            # column vanishing is damage, not a change of owner: refuse, and
            # never revoke on it.
            raise DnsNamesUnreadable("owner_id column missing while a user holds a token")
        return "dns_names_owner_changed"
    return None


def _sweep_device_tokens_for_dns_names() -> int:
    """At startup with the mode on: revoke every active token that
    _device_token_may_authenticate would refuse, each with a
    `device_token_revoked` ops event naming the reason. Idempotent (a second
    run finds nothing). If dns_names cannot be read, or is not positively
    healthy, nothing is revoked (the per-request check still refuses).

    Circuit breaker: a revoke cannot be undone (and replicates), so the sweep
    revokes NOTHING, and logs `device_token_sweep_held`, when dns_names has no
    rows at all while tokens are active, or when it would revoke more than
    half of the active tokens, unless DBBASIC_DEVICE_NAME_SWEEP_FORCE is true.
    Returns the number revoked."""
    if not _device_name_ownership_dns():
        return 0
    try:
        active = [r for r in object_device_tokens.read_rows(base_dir=_data_dir()) if r.active]
        if not active:
            return 0
        _require_healthy_dns_names()
        doomed: dict[str, str] = {}
        for row in active:
            reason = _device_token_may_authenticate(
                object_device_tokens.DeviceTokenCheck(
                    row.name, object_device_tokens.REASON_OK, row.hash_prefix,
                    row.owner_user_id, row.token_hash, row.dns_row_id,
                )
            )
            if reason is not None:
                doomed[row.token_hash] = reason
        if not doomed:
            return 0
        empty = not object_records.read_collection_records(DNS_NAMES_COLLECTION, base_dir=_data_dir())
        if (empty or len(doomed) * 2 > len(active)) and not _env_enabled(DEVICE_NAME_SWEEP_FORCE_ENV):
            _append_ops_auth_event(
                "device_token_sweep_held", identifier=DNS_NAMES_COLLECTION, method="device_token",
                label=f"would_revoke={len(doomed)} active={len(active)} dns_names_empty={str(empty).lower()}",
            )
            return 0
        revoked = object_device_tokens.revoke_where(
            lambda row: row.token_hash in doomed, base_dir=_data_dir()
        )
    except DnsNamesUnreadable as exc:
        _note_dns_names_unreadable(exc, "sweep")
        return 0
    except Exception:  # noqa: BLE001 - never stops the server starting
        return 0
    for row in revoked:
        _append_ops_auth_event(
            "device_token_revoked", identifier=row.name, user_id="dns_names_sweep", method="device_token",
            label=f"reason={doomed.get(row.token_hash, 'dns_names')} hash={row.hash_prefix}",
        )
    return len(revoked)


def _device_tokens_per_user() -> int:
    """DBBASIC_DEVICE_TOKENS_PER_USER; a value that is not a positive number
    is the default."""
    try:
        value = int(os.environ.get(DEVICE_TOKENS_PER_USER_ENV, "").strip())
    except ValueError:
        return DEFAULT_DEVICE_TOKENS_PER_USER
    return value if value > 0 else DEFAULT_DEVICE_TOKENS_PER_USER


def _device_token_manager(headers: dict[str, str]) -> tuple[tuple[int, str] | None, str | None, str]:
    """Who is managing device tokens: (error, user_id, actor).

    The admin token or an admin session (the admin gate, as for every
    /admin route) manages every name: user_id None. An ordinary signed-in
    user manages only their own names: user_id theirs. A device token never
    manages anything, valid or not.
    """
    if _device_token_credential(headers) is not None:
        return (403, "A device token cannot manage device tokens."), None, ""
    if _admin_token_gate_error(headers, "") is None:
        session = _current_identity_session(headers)
        actor = session.user_id if session is not None and session.user_id else "admin_token"
        return None, None, actor
    user_id = _signed_in_user_id(headers)
    if not user_id:
        return (401, "Unauthorized"), None, ""
    return None, user_id, user_id


async def _send_device_name_refusal(send) -> None:
    """THE one answer a signed-in user gets with dns_names ownership on for a
    name they may not manage: unknown, someone else's, unassigned, malformed,
    or a name with no token to revoke. Same status and same bytes every time,
    so the answer cannot be used to probe names. (Also the long-standing
    "No such device name" 404 of a revoke.)"""
    await _send_json(send, {"status": "error", "error": "No such device name"}, status=404)


async def _send_dns_names_unavailable(send, exc: BaseException, where: str) -> None:
    """dns_names cannot be read: refuse (503, same for every name, so it
    probes nothing) and write an ops event."""
    _note_dns_names_unreadable(exc, where)
    await _send_json(
        send,
        {"status": "error", "error": "Device name ownership cannot be checked right now.",
         "code": "dns_names_unavailable"},
        status=503,
    )


async def _handle_admin_device_tokens(
    send,
    method: str,
    name: str | None,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Issue (POST, the raw token returned ONCE), list (GET) and revoke
    (DELETE /admin/device-tokens/{name}) per-name device tokens.

    The admin gate manages every name; a signed-in user only their own
    (_may_manage_device_name). Another user's name is "No such device name"
    (404) on revoke, the same answer as a name with no token, and is not
    listed; issuing for it is refused (403), since issuing for a free name
    claims it.
    """
    if (method == "DELETE") != (name is not None) or method not in {"GET", "POST", "DELETE"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    error, user_id, actor = _device_token_manager(headers)
    if error is not None:
        status, message = error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return
    dns_mode = _device_name_ownership_dns()
    base_dir = _data_dir()

    def make_may_manage(name_text: str | None, action: str):
        # Admin (user_id None) is unrestricted by default; with dns_names
        # ownership issuing for it needs a row too.
        if user_id is None and not dns_mode:
            return None
        return lambda owner: _may_manage_device_name(user_id, owner, name_text, action=action)

    if method == "GET":
        try:
            if dns_mode and user_id is not None:
                # Only names whose row they own, and only tokens they or the
                # admin issued: a token another user issued before the name
                # moved is not shown, nor is its owner's id.
                tokens = [
                    token for token in object_device_tokens.list_tokens(base_dir=base_dir)
                    if token["owner_user_id"] in (None, user_id)
                    and _may_manage_device_name(user_id, None, token["name"], action="list")
                ]
            else:
                tokens = object_device_tokens.list_tokens(base_dir=base_dir, owner_user_id=user_id)
        except DnsNamesUnreadable as exc:
            await _send_dns_names_unavailable(send, exc, "list")
            return
        except (OSError, ValueError) as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        await _send_json(send, {"status": "ok", "device_tokens": tokens, "count": len(tokens)})
        return

    if method == "POST":
        if user_id is not None and not dns_mode and not _env_enabled(DEVICE_TOKENS_USER_ISSUE_ENV):
            # One answer for every name, free, taken or malformed, and before the
            # body is read: a signed-in user learns nothing about which names exist.
            await _send_json(
                send,
                {
                    "status": "error",
                    "error": (
                        "Only the operator (admin) issues device tokens on this server; "
                        "ask them to issue one for your name."
                    ),
                },
                status=403,
            )
            return
        try:
            payload = _parse_json_body(body)
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        issue_name = payload.get("name")
        if dns_mode:
            try:
                issue_name = object_device_tokens.normalize_name(issue_name)
            except object_device_tokens.InvalidDeviceTokenError as exc:
                if user_id is not None:
                    # A malformed name looks exactly like an unknown one.
                    await _send_device_name_refusal(send)
                    return
                await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
                return
        try:
            decide = make_may_manage(issue_name, "issue")
            row_id = ""
            if dns_mode:
                # The token is tied to this row; the decision (made under the
                # store's lock) must be about the same row.
                found = _dns_names_row(issue_name)
                row_id = (found or {}).get("id") or ""
                inner = decide

                def decide(owner, _inner=inner, _row_id=row_id):  # noqa: F811
                    again = _dns_names_row(issue_name)
                    return _inner(owner) and (again is None or again.get("id") == _row_id)
            row, raw_token, revoked = object_device_tokens.issue_token(
                issue_name, user_id, base_dir=base_dir, may_manage=decide,
                max_active_names=None if user_id is None else _device_tokens_per_user(),
                owner_is_issuer=dns_mode, dns_row_id=row_id,
            )
        except DnsNamesUnreadable as exc:
            await _send_dns_names_unavailable(send, exc, "issue")
            return
        except object_device_tokens.DeviceNameLimitReached:
            limit = _device_tokens_per_user()
            await _send_json(
                send,
                {
                    "status": "error",
                    "error": (
                        f"You already have {limit} active device names, the most allowed. "
                        "Revoke one you no longer use first."
                    ),
                    "limit": limit,
                },
                status=409,
            )
            return
        except object_device_tokens.DeviceNameRefused:
            if dns_mode:
                if user_id is not None:
                    await _send_device_name_refusal(send)
                else:
                    await _send_json(
                        send,
                        {
                            "status": "error",
                            "error": (
                                f"No {DNS_NAMES_COLLECTION} row exists for this name. "
                                "Create it in the DNS app first."
                            ),
                        },
                        status=404,
                    )
                return
            await _send_json(
                send,
                {"status": "error", "error": "You cannot issue a token for this name."},
                status=403,
            )
            return
        except object_device_tokens.InvalidDeviceTokenError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        label = f"hash={row.hash_prefix}"
        if revoked is not None:
            label += f" revoked={revoked.hash_prefix}"
        _append_ops_auth_event(
            "device_token_issued", identifier=row.name, user_id=actor, method="device_token_admin", label=label
        )
        # The ONLY time the raw token is ever returned.
        await _send_json(
            send,
            {"status": "ok", "token": raw_token, "rotated": revoked is not None, **row.public()},
            status=201,
        )
        return

    revoke_name = name
    if dns_mode and user_id is not None:
        try:
            revoke_name = object_device_tokens.normalize_name(name)
        except object_device_tokens.InvalidDeviceTokenError:
            await _send_device_name_refusal(send)
            return
    try:
        revoked = object_device_tokens.revoke_token(
            revoke_name, base_dir=base_dir,
            may_manage=None if user_id is None else make_may_manage(revoke_name, "revoke"),
        )
    except object_device_tokens.InvalidDeviceTokenError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except DnsNamesUnreadable as exc:
        await _send_dns_names_unavailable(send, exc, "revoke")
        return
    except OSError as exc:
        await _send_identity_store_error(send, exc, headers)
        return
    if revoked is None:
        await _send_device_name_refusal(send)
        return
    _append_ops_auth_event(
        "device_token_revoked", identifier=revoked.name, user_id=actor, method="device_token_admin",
        label=f"hash={revoked.hash_prefix}",
    )
    await _send_json(send, {"status": "ok", "revoked": True, "name": revoked.name})


async def _handle_admin_identity_sources_forget(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Drop cached identity-source answers so a revocation takes effect now.

    Body: {"token_hash": "<sha256 hex of the Authorization header value>"}
    or {"all": true}. Raw tokens are never accepted, logged or echoed.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    gate_error = _admin_token_gate_error(
        headers, f"Forgetting identity cache entries requires {ADMIN_TOKEN_ENV}."
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return
    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    token_hash = payload.get("token_hash")
    forget_all = payload.get("all") is True
    valid_hash = isinstance(token_hash, str) and re.fullmatch(r"[0-9a-f]{64}", token_hash)
    if forget_all == bool(valid_hash) or set(payload) - {"token_hash", "all"}:
        await _send_json(
            send,
            {
                "status": "error",
                "error": 'Send exactly one of {"token_hash": "<64 hex chars>"} or {"all": true}',
            },
            status=400,
        )
        return
    forgotten = await asyncio.to_thread(
        object_identity_sources.forget, None if forget_all else token_hash
    )
    await _send_json(send, {"status": "ok", "forgotten": forgotten})


async def _handle_daemon_status(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Daemon status requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        payload = object_daemon_status.daemon_status(
            base_dir=_data_dir(),
            rate_limit_dir=_rate_limit_dir(),
            event_keep_count=_event_keep_count(),
            event_keep_seconds=_event_keep_seconds(),
        )
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not build daemon status: {exc}"},
            status=500,
        )
        return

    await _send_json(send, payload)


async def _handle_daemon_scheduler_tasks(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Daemon scheduler controls require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            tasks = object_daemon_control.list_scheduler_tasks(
                base_dir=_data_dir(),
                status=_optional_query_text(query, "status"),
                limit=_query_int(query, "limit", default=100, minimum=1, maximum=1000),
                offset=_query_int(query, "offset", default=0, minimum=0),
                include_payload=_optional_query_bool(query, "include_payload") is True,
            )
        except (object_daemon_control.DaemonControlError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not read scheduler tasks: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", **tasks})
        return

    if method == "POST":
        try:
            task = object_daemon_control.create_scheduler_task(
                _parse_json_body(body),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
                include_payload=_optional_query_bool(query, "include_payload") is True,
            )
        except (
            object_daemon_control.DaemonControlError,
            InvalidObjectIdError,
            ValueError,
        ) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not create scheduler task: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "task": task}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_daemon_scheduler_task(
    send,
    method: str,
    task_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Daemon scheduler controls require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    clean_task_id = urllib.parse.unquote(task_id)
    if method in {"PATCH", "PUT"}:
        try:
            task = object_daemon_control.update_scheduler_task(
                clean_task_id,
                _parse_json_body(body),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
            )
        except (
            object_daemon_control.DaemonControlError,
            InvalidObjectIdError,
            ValueError,
        ) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_daemon_control.DaemonItemNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not update scheduler task: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "task": task})
        return

    if method == "DELETE":
        try:
            task = object_daemon_control.delete_scheduler_task(clean_task_id, base_dir=_data_dir())
        except object_daemon_control.DaemonControlError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_daemon_control.DaemonItemNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not delete scheduler task: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "deleted": True, "task": task})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_daemon_queue_messages(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Daemon queue controls require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            messages = object_daemon_control.list_queue_messages(
                base_dir=_data_dir(),
                status=_optional_query_text(query, "status"),
                queue_name=_optional_query_text(query, "queue_name"),
                limit=_query_int(query, "limit", default=100, minimum=1, maximum=1000),
                offset=_query_int(query, "offset", default=0, minimum=0),
                include_payload=_optional_query_bool(query, "include_payload") is True,
            )
        except (object_daemon_control.DaemonControlError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not read queue messages: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", **messages})
        return

    if method == "POST":
        try:
            message = object_daemon_control.enqueue_message(
                _parse_json_body(body),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
                include_payload=_optional_query_bool(query, "include_payload") is True,
            )
        except (
            object_daemon_control.DaemonControlError,
            InvalidObjectIdError,
            ValueError,
        ) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not enqueue message: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "message": message}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_daemon_queue_message(
    send,
    method: str,
    message_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Daemon queue controls require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    clean_message_id = urllib.parse.unquote(message_id)
    if method in {"PATCH", "PUT"}:
        try:
            message = object_daemon_control.update_queue_message(
                clean_message_id,
                _parse_json_body(body),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
            )
        except (object_daemon_control.DaemonControlError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_daemon_control.DaemonItemNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not update queue message: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "message": message})
        return

    if method == "DELETE":
        try:
            message = object_daemon_control.delete_queue_message(clean_message_id, base_dir=_data_dir())
        except object_daemon_control.DaemonControlError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_daemon_control.DaemonItemNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not delete queue message: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "deleted": True, "message": message})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


def _admin_status_payload() -> dict[str, Any]:
    health = _health_payload(include_metrics=True)
    # A broken permission policy must not take the console's status page down:
    # the parts that need the policy (collection and schema names, package
    # plans) are marked unavailable instead of guessed, and the alert says why.
    policy_error = _policy_read_error()
    unavailable: list[str] = []
    collections: list[Any] | None
    schemas: list[Any] | None
    try:
        collections = object_collections.list_collections(base_dir=_data_dir())
        schemas = object_schemas.list_schemas(base_dir=_data_dir())
    except (OSError, ValueError):
        if policy_error is None:
            raise
        collections = schemas = None
        unavailable += ["collections", "schemas"]
    try:
        packages = _admin_package_summaries()
    except (OSError, ValueError):
        if policy_error is None:
            raise
        packages = []
        unavailable.append("packages")
    permissions = _permissions_status_payload()

    enforcement_problem = _permission_enforcement_problem()
    scheduled_backups = _scheduled_backups_payload()
    backup_alert = _scheduled_backup_alert(scheduled_backups)
    return {
        "status": health["status"],
        "timestamp": health["timestamp"],
        "version": health["version"],
        "build_commit": _build_commit(),
        "station_id": health["station_id"],
        # Things an operator must read first. Empty when all is well.
        "alerts": [
            alert
            for alert in (
                _policy_file_alert(policy_error),
                enforcement_problem,
                backup_alert,
                _login_lockout_alert(),
                _identity_source_alert(),
                _identity_audience_alert(),
                _policy_findings_alert(policy_error),
            )
            if alert
        ],
        # Last backup and restore test, their ages, and what is wrong.
        "scheduled_backups": scheduled_backups,
        "health": health,
        "inventory": {
            "objects": health["objects"]["count"],
            "collections": None if collections is None else len(collections),
            "schemas": None if schemas is None else len(schemas),
            "packages": None if "packages" in unavailable else len(packages),
            # Counts that need the permission policy are null while it cannot
            # be read, and named here (the key is absent on a healthy box).
            **({"unavailable": unavailable} if unavailable else {}),
        },
        "capabilities": _admin_capabilities_payload(),
        "packages": packages,
        "permissions": {
            "enforcement_enabled": permissions["permissions"]["enforcement_enabled"],
            "audit_enabled": permissions["permissions"]["audit_enabled"],
            "mode": permissions["permissions"]["mode"],
            "policy": permissions["policy"],
            "readiness": permissions["readiness"],
            "warnings": permissions["warnings"],
        },
    }


def _policy_read_error() -> str | None:
    """Why the permission policy cannot be read right now, or None when it can."""
    try:
        object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError) as exc:
        return _policy_unavailable_error(exc)
    return None


def _policy_file_alert(policy_error: str | None) -> str | None:
    """The alert for a policy file that cannot be used, in any permission mode."""
    if policy_error is None:
        return None
    detail = policy_error.split(": ", 1)[1] if ": " in policy_error else policy_error
    what = "could not be read" if policy_error.startswith("Permission policy could not") else "is invalid"
    return (
        f"Permission policy file {what}: {detail}. Non-admin requests get 503 "
        "permission_policy_unavailable while enforcement is on; repair it with "
        "PUT /permissions/policy (admin token); GET /permissions/policy returns the "
        "file's text."
    )


def _policy_findings_alert(policy_error: str | None) -> str | None:
    """The /admin/status alert while the stored policy holds a DRON mistake
    the engine reads loosely (object_permissions.stored_policy_findings).
    The box goes on deciding exactly as before; this says what that means.
    Names rules by index and package tag and keys, never a rule's reason."""
    if policy_error is not None:
        return None  # the invalid-policy alert says more
    # Warnings (a broad write, a collection or role that does not exist, a
    # duplicate) are not in this list: they are not "mistakes the engine
    # reads loosely", and /permissions/status lists them.
    findings = object_permission_store.stored_policy_findings(_data_dir())
    if not findings:
        return None
    serious = [finding for finding in findings if finding["serious"]]
    if serious:
        shown = "; ".join(object_permissions.finding_text(finding) for finding in serious[:3])
        more = f" (and {len(serious) - 3} more)" if len(serious) > 3 else ""
        rest = len(findings) - len(serious)
        others = f" {rest} smaller mistake(s) too." if rest else ""
        # A finding with applied False is a widened allow the fail-closed
        # setting has stopped applying (object_permissions.apply_fail_closed).
        stopped = sum(1 for finding in serious if finding.get("applied") is False)
        state = (
            f"{stopped} allow rule(s) named here are not applied "
            f"({object_permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV} is on); nothing else was changed."
            if stopped else
            "These rules ARE in effect right now, as the engine reads them and not as written "
            "(a widened allow applies in full; a deny that cannot apply protects nothing); "
            "to stop applying the widened allows at once, set "
            f"{object_permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV} and restart."
        )
        return (
            f"Permission policy file has {len(serious)} mistake(s) that let it allow MORE than "
            f"written: {shown}{more}.{others} {state} "
            "GET /permissions/status lists each; fix them and PUT /permissions/policy (admin token)."
        )
    return (
        f"Permission policy file has {len(findings)} mistake(s) DRON refuses that the engine reads "
        "loosely (none widens access): GET /permissions/status lists each; fix them and "
        "PUT /permissions/policy (admin token)."
    )


def _admin_capabilities_payload() -> dict[str, Any]:
    enforcement_problems = _permission_enforcement_problems()
    return {
        "source_writes": {
            "enabled": _env_enabled(SOURCE_WRITES_ENV),
            "env": SOURCE_WRITES_ENV,
        },
        "file_writes": {
            "enabled": _env_enabled(FILE_WRITES_ENV),
            "env": FILE_WRITES_ENV,
            "max_bytes": _max_object_file_bytes(),
            "max_bytes_env": MAX_OBJECT_FILE_BYTES_ENV,
        },
        "package_installs": {
            "enabled": _env_enabled(PACKAGE_INSTALLS_ENABLED_ENV),
            "env": PACKAGE_INSTALLS_ENABLED_ENV,
        },
        "package_restore": {
            "enabled": _env_enabled(PACKAGE_RESTORE_ENABLED_ENV),
            "env": PACKAGE_RESTORE_ENABLED_ENV,
        },
        "overrides": {
            "enabled": get_override_root() is not None,
            "env": object_namespace.OVERRIDES_DIR_ENV,
        },
        "packages": {
            "available": True,
            "can_install": _env_enabled(PACKAGE_INSTALLS_ENABLED_ENV),
            "can_restore": _env_enabled(PACKAGE_RESTORE_ENABLED_ENV),
            "install_env": PACKAGE_INSTALLS_ENABLED_ENV,
        },
        "backups": {
            "available": True,
            "can_create": True,
            "can_download": True,
            "can_preview": True,
            "can_restore": False,
            **_backup_schedule_payload(),
        },
        "storage": {
            "append_collections": len(
                object_schemas.list_append_storage_collections(base_dir=_data_dir())
            ),
        },
        "permission_enforcement": {
            "enabled": _permission_enforcement_enabled(),
            "requested": _permission_enforcement_requested(),
            # Deprecated, always False: requested enforcement is always effective.
            "blocked": _permission_enforcement_blocked(),
            "mode": _permission_mode(),
            "env": PERMISSION_ENFORCEMENT_ENV,
            "problems": enforcement_problems,
            # Deprecated alias of `problems`, kept one release.
            "blockers": enforcement_problems,
            "fix": _permission_enforcement_fix() if enforcement_problems else None,
        },
        "permission_audit": {
            "enabled": _permission_audit_enabled(),
            "env": PERMISSION_AUDIT_ENV,
        },
        "record_events": {
            "enabled": _record_events_enabled(),
            "env": RECORD_EVENTS_ENV,
            "keep_count": _event_keep_count(),
            "keep_seconds": _event_keep_seconds(),
        },
        "filtering": {
            "enabled": _filtering_enabled(),
            "env": FILTERING_ENABLED_ENV,
        },
        "event_handlers": {
            "enabled": object_handlers.handlers_enabled(),
            "env": object_handlers.HANDLERS_ENABLED_ENV,
        },
        "worker_pool": {
            "enabled": _worker_pool_size() > 0,
            "size": _worker_pool_size(),
            "env": object_worker_pool.WORKER_POOL_SIZE_ENV,
        },
        # Whether u_<uid>_* objects can run here (launcher, Landlock ABI >= 4, not
        # root) and, if not, why: docs/runtime-contract.md "User Object Isolation".
        "user_code_isolation": {
            **object_sandbox.isolation_status(),
            "env": object_sandbox.ISOLATION_ENV,
            "spares": int(object_sandbox._env_number(object_sandbox.POOL_SIZE_ENV, object_sandbox.DEFAULT_POOL_SIZE)),
            "spares_env": object_sandbox.POOL_SIZE_ENV,
        },
        "identity": {
            "trusted_headers_enabled": _env_enabled(PERMISSION_TRUST_HEADERS_ENV),
            "require_known_identity_users": _env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            "session_login_enabled": _env_enabled(SESSION_LOGIN_ENV),
            "session_login_token_configured": bool(os.environ.get(SESSION_LOGIN_TOKEN_ENV, "")),
            "session_admin_gates_enabled": _env_enabled(SESSION_ADMIN_GATES_ENV),
            "session_admin_gates_env": SESSION_ADMIN_GATES_ENV,
            "password_login_enabled": _env_enabled(PASSWORD_LOGIN_ENV),
            "identity_source_configured": bool(object_identity_sources.configured_sources()),
            "identity_source_refused": _identity_source_refusal(),
            "password_login_env": PASSWORD_LOGIN_ENV,
            "signup_enabled": _signup_available(),
            "signup_env": object_signup.SIGNUP_ENV,
            "signup_blockers": _signup_blockers(),
            "password_reset_enabled": _password_reset_available(),
            "password_reset_env": object_signup.PASSWORD_RESET_ENV,
            "password_reset_blockers": _password_reset_blockers(),
            "public_url": object_signup.public_url(),
            "public_url_env": object_signup.PUBLIC_URL_ENV,
        },
        "limits": {
            "max_request_bytes": _max_request_bytes(),
            "max_object_file_bytes": _max_object_file_bytes(),
            "max_concurrent_requests": _max_concurrent_requests(),
            "max_concurrent_executions": _max_concurrent_executions(),
            "rate_limit_requests": _rate_limit_requests(),
            "rate_limit_window_seconds": _rate_limit_window_seconds(),
            "object_timeout_seconds": _object_timeout_seconds(),
        },
    }


def _admin_package_summaries() -> list[dict[str, Any]]:
    packages = _list_all_packages()
    return [_admin_package_summary(package) for package in packages]


def _admin_package_summary(package: Mapping[str, Any]) -> dict[str, Any]:
    package_id = str(package["id"])
    plan = object_packages.dry_run_package(
        package_id,
        root=_root_for_package(package_id),
        base_dir=_data_dir(),
    )
    changes = object_package_changes.list_package_changes(
        package_id,
        base_dir=_data_dir(),
        limit=1,
    )
    installed = _package_plan_installed_count(plan)
    total = _package_plan_installable_count(plan)
    summary = dict(package)
    summary["status"] = _package_install_status(installed=installed, total=total)
    summary["install"] = {
        "installed_count": installed,
        "installable_count": total,
        "safe_to_install": bool(plan.get("safe_to_install")),
        "install_enabled": _env_enabled(PACKAGE_INSTALLS_ENABLED_ENV),
        "warnings": list(plan.get("warnings", [])),
    }
    summary["changes"] = {
        "total": changes["total"],
        "latest": changes["changes"][0] if changes["changes"] else None,
    }
    return summary


def _package_plan_installed_count(plan: Mapping[str, Any]) -> int:
    count = 0
    for section in ("objects", "schemas", "seed"):
        count += sum(1 for entry in plan.get(section, []) if entry.get("installed"))
    count += sum(1 for entry in plan.get("migrations", []) if entry.get("applied"))
    return count


def _package_plan_installable_count(plan: Mapping[str, Any]) -> int:
    return sum(
        len(plan.get(section, []))
        for section in ("objects", "schemas", "seed", "migrations")
    )


def _package_install_status(*, installed: int, total: int) -> str:
    if total == 0:
        return "available"
    if installed == total:
        return "installed"
    if installed > 0:
        return "partial"
    return "available"


async def _handle_permissions_status(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    gate_error = _permissions_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _send_json(send, _permissions_status_payload())


def _permissions_status_payload() -> dict[str, Any]:
    permissions = {
        **_permission_readiness_inputs(),
        "enforcement_enabled": _permission_enforcement_enabled(),
        "enforcement_requested": _permission_enforcement_requested(),
        "enforcement_blocked": _permission_enforcement_blocked(),
        "allow_unready_enforcement": _permission_unready_enforcement_allowed(),
        "audit_enabled": _permission_audit_enabled(),
        "mode": _permission_mode(),
    }
    return object_permission_status.build_permissions_status(
        base_dir=_data_dir(),
        permissions=permissions,
        require_known_identity_users_env=REQUIRE_KNOWN_IDENTITY_USERS_ENV,
    )


def _permission_readiness_inputs() -> dict[str, Any]:
    return {
        "admin_token_configured": bool(os.environ.get(ADMIN_TOKEN_ENV, "")),
        "trusted_headers_enabled": _env_enabled(PERMISSION_TRUST_HEADERS_ENV),
        "require_known_identity_users": _env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
        "session_login_enabled": _env_enabled(SESSION_LOGIN_ENV),
        "session_login_token_configured": bool(os.environ.get(SESSION_LOGIN_TOKEN_ENV, "")),
        "password_login_enabled": _env_enabled(PASSWORD_LOGIN_ENV),
        # A valid DBBASIC_IDENTITY_VERIFY_URL (no network call: it only parses).
        "identity_source_configured": bool(object_identity_sources.configured_sources()),
        # Why a DBBASIC_IDENTITY_VERIFY_URL that is set was refused, or None.
        "identity_source_refused": _identity_source_refusal(),
    }


def _identity_source_refusal() -> str | None:
    """Why the identity source the environment names was refused, or None
    (none named, or it was accepted). The reason names settings, never the
    secret or the URL. Never raises."""
    try:
        return object_identity_sources.configuration_error()
    except Exception as exc:  # noqa: BLE001
        return f"identity source configuration could not be checked ({type(exc).__name__})"


def _identity_source_alert() -> str | None:
    """The /admin/status alert while a configured identity source is refused:
    the startup log line is otherwise the only sign, and its users arrive as
    anonymous."""
    reason = _identity_source_refusal()
    if not reason:
        return None
    return (
        f"Identity source refused, none is in use: {reason}. Sign-ins from it are treated as anonymous. "
        f"Fix {object_identity_sources.IDENTITY_VERIFY_URL_ENV}, {object_identity_sources.IDENTITY_AUDIENCE_ENV} "
        f"and, for a host that is not loopback, {object_identity_sources.IDENTITY_VERIFY_SECRET_ENV} "
        f"(or unset {object_identity_sources.IDENTITY_VERIFY_URL_ENV}), then restart."
    )


async def _handle_permissions_policy(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error_with_reason(
        headers, f"Permissions API requires {ADMIN_TOKEN_ENV}.", "Requests for the permissions policy"
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            policy = object_permission_store.load_policy(_data_dir())
        except (OSError, ValueError) as exc:
            # The console opens this to repair the file: answer with what is
            # wrong and (when the file can be read) its text, never a 500.
            await _send_json(send, _broken_policy_payload(exc))
            return

        await _send_json(
            send,
            {
                "status": "ok",
                "policy": object_permissions.policy_to_dict(policy),
            },
        )
        return

    if method == "PUT":
        try:
            payload = _parse_json_body(body)
            policy_payload = _policy_payload_from_request(payload)
            # Beside "policy", never inside it: a policy has no such key.
            confirm = payload.get("confirm_combining") if "policy" in payload else None
            # Off the event loop: a switch of combining mode judges every
            # owned row (up to the report's row limit per collection).
            policy = await asyncio.to_thread(
                object_permission_store.replace_policy,
                policy_payload, _data_dir(),
                confirm_combining=confirm if isinstance(confirm, str) else None)
            warnings = object_permission_store.policy_warnings(policy_payload, _data_dir())
        except object_permission_store.CombiningSwitchUnconfirmed as exc:
            # DRON A1: a change of combining mode is confirmed against the
            # report of what it changes (for dron-1, what owners lose).
            # Nothing was written; the report is the preview.
            await _send_json(
                send,
                {"status": "error", "error": str(exc), "code": "combining_switch_unconfirmed",
                 "combining_report": exc.report, "combining_report_hash": exc.report_hash},
                status=409,
            )
            return
        except object_permissions.PolicyDeclarationError as exc:
            # Held to DRON at save: each mistake by rule index, package tag
            # and key, so a console can point at it. Nothing was written.
            await _send_json(
                send,
                {"status": "error", "error": str(exc), "problems": exc.problems},
                status=400,
            )
            return
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not save permission policy: {exc}"},
                status=500,
            )
            return

        await _send_json(
            send,
            {
                "status": "ok",
                "policy": object_permissions.policy_to_dict(policy),
                # Saved as written; these only say what looks like a mistake
                # (object_permissions.policy_warnings). Nothing was refused.
                "warnings": warnings,
            },
        )
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


POLICY_RAW_MAX_BYTES = 64 * 1024


def _broken_policy_payload(exc: BaseException) -> dict[str, Any]:
    """GET /permissions/policy for a policy that cannot be loaded (admin token only).

    policy is null, error says why, raw is the file's first 64 KB as text
    (raw_truncated says whether more follows); raw is left out when the file
    cannot be read at all.
    """
    payload: dict[str, Any] = {
        "status": "ok",
        "policy": None,
        "error": _policy_unavailable_error(exc),
    }
    try:
        with open(object_permission_store.policy_path(_data_dir()), "rb") as handle:
            data = handle.read(POLICY_RAW_MAX_BYTES + 1)
    except (OSError, ValueError):
        return payload
    payload["raw"] = data[:POLICY_RAW_MAX_BYTES].decode("utf-8", errors="replace")
    payload["raw_truncated"] = len(data) > POLICY_RAW_MAX_BYTES
    return payload


async def _handle_permissions_check(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _permissions_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        payload = _parse_json_body(body)
        policy = _policy_for_check_request(payload)
        subject = object_permissions.subject_from_dict(payload.get("subject", payload.get("user")))
        action = _required_payload_text(payload, "action")
        collection = _optional_payload_text(payload, "collection")
        object_id = _optional_payload_text(payload, "object_id")
        record = _optional_record_payload(payload)
        checked_at = _optional_datetime_payload(payload, "now")
        check_method = _optional_payload_text(payload, "method")
        if check_method is not None:
            check_method = check_method.strip().upper()
            if check_method not in _METHOD_PERMISSION_ACTION:
                raise ValueError("Request JSON field 'method' must be GET, POST, PUT or DELETE")
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    if (
        object_id is not None
        and _foreign_user_object_for_subject(object_id, subject, policy)
        and not _share_admits_subject(object_id, subject, action, check_method)
    ):
        # Every route that runs or reads an object by id answers a
        # non-owner the owner rule's 404 before the gate is asked (snoop
        # F3: the preview said "allowed: registered rule" where the real
        # call said "Object not found"). The preview answers the same.
        decision = _foreign_user_object_decision(object_id)
    elif object_id is not None:
        # A question about an object is the route gate's question, so it
        # gets the route gate's answer: same function, and the collection
        # the gate would read out of the id, not one the caller names.
        decision = _object_permission_decision(
            subject, action, policy, object_id, record=record, now=checked_at)
    else:
        decision = object_permissions.check_permission(
            subject,
            action,
            policy=policy,
            collection=collection,
            record=record,
            now=checked_at,
        )
    await _send_json(
        send,
        {
            "status": "ok",
            "decision": object_permissions.decision_to_dict(decision),
        },
    )


# Where the subject `user` resolves to can be wider than what one of the
# person's own credentials carries. Fixed text, given with every `user`
# answer; the decision is not changed to match any one credential.
_WHY_USER_CAVEATS = (
    "This answer uses all of the user's current roles and subscriptions. A session created "
    "with an explicit roles or subscriptions list carries only that subset (capped by the "
    "user's current roles), so such a session may be refused what this answer allows.",
    "An API key carries the user's own subscriptions, not their account's, so a request made "
    "with an API key may be refused a 'subscription:' rule that this answer allows.",
)
_WHY_KEYS = frozenset({"user", "subject", "action", "collection", "id", "fields", "now"})
_WHY_ENFORCEMENT_NOTES = {
    "enforced": "Permissions are enforced: a request would get this decision.",
    "audit": ("Permissions are audited, not enforced: a request would be served whatever this "
              "says, and the decision would be logged."),
    "off": ("Permission enforcement is off: a request would be served without asking the "
            "policy. This is what the policy would decide if it were on."),
}


async def _handle_permissions_why(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """POST /permissions/why: would this person be allowed this action, and
    why (DRON owner decision A7). object_permission_why builds the answer.

    ADMIN-ONLY, by the owner's decision: the trace names rules, their
    principals, other people's roles and whether a row matched a filter, so
    nobody else may ask it, about anyone, themselves included. The gate is
    _permissions_gate_error, the one every /permissions/* route uses: the
    admin token, or (with DBBASIC_ENABLE_SESSION_ADMIN_GATES) a session
    holding one of the policy's admin roles. There is no lesser
    "policy reader" role to let in.

    Read-only: it reads the policy, the person's identity rows, the row
    and the schema; it writes nothing (no audit entry, no ops row, no
    session touched -- the person is read from users.tsv, never through a
    session lookup, which can end sessions) and runs no hook or handler.
    The answer names a row's fields, never their values.
    """
    gate_error = _permissions_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        payload = _parse_json_body(body)
        unknown = sorted(set(payload) - _WHY_KEYS)
        if unknown:
            raise ValueError(f"Unknown request JSON field(s): {', '.join(unknown)} "
                             f"(expected {', '.join(sorted(_WHY_KEYS))})")
        if ("user" in payload) == ("subject" in payload):
            raise ValueError("Name exactly one of 'user' (a user id, resolved from the identity "
                             "store) or 'subject' (an explicit principal set; {} is anonymous)")
        action = _required_payload_text(payload, "action").strip().lower()
        if action not in object_permissions.ADMIN_ACTIONS:
            raise ValueError(f"Request JSON field 'action' must be one of "
                             f"{', '.join(sorted(object_permissions.ADMIN_ACTIONS))}")
        collection = _required_payload_text(payload, "collection").strip()
        if not object_collections.validate_collection_name(collection):
            raise ValueError(f"Invalid collection name: {collection}")
        record_id = _optional_payload_text(payload, "id")
        if record_id is not None and not object_records.validate_record_id(record_id):
            raise ValueError(f"Invalid record id: {record_id}")
        asked_fields = payload.get("fields")
        if asked_fields is not None and not (
                isinstance(asked_fields, list)
                and all(isinstance(name, str) and name for name in asked_fields)):
            raise ValueError("Request JSON field 'fields' must be a list of field names")
        checked_at = _optional_datetime_payload(payload, "now")
        user_id = _required_payload_text(payload, "user").strip() if "user" in payload else None
        if "subject" in payload:
            explicit = payload["subject"]
            if not isinstance(explicit, dict):
                raise ValueError("Request JSON field 'subject' must be an object ({} is anonymous)")
            subject = object_permissions.subject_from_dict(explicit)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    try:
        policy = object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError) as exc:
        # Nothing to explain: answered as every admin route that needs the
        # policy answers a broken one (503, the detail for the operator).
        # A stored policy naming a combining mode this server does not
        # know is refused here, as everywhere.
        await _send_policy_unavailable(send, headers, _policy_unavailable_error(exc))
        return

    identity: dict[str, Any] | None = None
    if user_id is not None:
        try:
            resolved = _why_subject_for_user(user_id)
        except (OSError, ValueError) as exc:
            await _send_identity_store_error(send, exc, headers)
            return
        if resolved is None:
            await _send_json(send, {
                "status": "error",
                "code": "user_not_found",
                "error": (f"No user '{user_id}' in this box's identity store. To ask about a "
                          "person it does not hold (one an identity source vouches for, or "
                          "someone not yet created), name them as 'subject' with their roles."),
            }, status=404)
            return
        subject, identity = resolved
        subject_from = "identity_store"
    else:
        subject_from = "request"

    record: dict[str, Any] | None = None
    if record_id is not None:
        try:
            record = object_records.get_collection_record(collection, record_id, base_dir=_data_dir())
        except (object_collections.CollectionNotFoundError, object_records.RecordNotFoundError):
            await _send_json(send, {"status": "error", "code": "not_found",
                                    "error": f"Record not found: {collection}/{record_id}"}, status=404)
            return
        except (OSError, ValueError) as exc:
            await _send_json(send, {"status": "error",
                                    "error": f"Could not read {collection}/{record_id}: {exc}"},
                             status=500)
            return

    try:
        schema_fields = object_field_permissions._schema_field_map(
            collection, base_dir=_data_dir(), roots=None)
    except (OSError, ValueError) as exc:
        await _send_json(send, {"status": "error",
                                "error": f"Could not read the schema of {collection}: {exc}"},
                         status=500)
        return
    if asked_fields is not None:
        field_names = list(dict.fromkeys(asked_fields))
    else:
        # Every field the schema declares, then any the row holds that it
        # does not: the names only.
        field_names = list(dict.fromkeys([*schema_fields, *(record or {})]))

    explained = object_permission_why.explain(
        subject, action, policy=policy, collection=collection, record=record,
        now=checked_at, field_names=field_names, schema_fields=schema_fields)
    mode = _permission_mode()
    answer: dict[str, Any] = {
        "status": "ok",
        "question": {
            "action": action,
            "collection": collection,
            "id": record_id,
            "fields": asked_fields,
            "now": checked_at.isoformat() if checked_at is not None else None,
        },
        "subject": {
            **_permission_subject_payload(subject),
            # Record shares decide a `$shared_records` row filter; the ids
            # are the operator's own grants, never record contents.
            "shared_records": {name: list(ids) for name, ids in sorted(subject.shared_records.items())},
            "from": subject_from,
        },
        "enforcement": {
            "mode": mode,
            "applied": mode == "enforced",
            "note": _WHY_ENFORCEMENT_NOTES[mode],
        },
        **explained,
    }
    if identity is not None:
        answer["identity"] = identity
        answer["caveats"] = list(_WHY_USER_CAVEATS)
    if record_id is not None:
        answer["record"] = {"id": record_id, "found": True, "field_names": sorted(record or {})}
    await _send_json(send, answer)


def _why_subject_for_user(
    user_id: str,
) -> tuple[object_permissions.PermissionSubject, dict[str, Any]] | None:
    """The subject a session of ``user_id`` would carry, read from users.tsv
    and accounts.tsv as they are now, with their project grants and record
    shares; None when the store has no row for them. OSError when a file
    cannot be read.

    Read only: object_identity.user_record / account_record /
    member_account (stat-cached reads), not resolve_session_token, which
    ends the sessions of a disabled user or account. The roles and
    subscriptions are those resolve_session_token gives a session now
    (users.tsv's roles, the user's own subscriptions plus an active
    account's). ``identity`` says whether such a person could act at all:
    a disabled user or an unusable account is refused before the policy is
    read, so the answer below it is what the policy says, not what they
    would get."""
    base_dir = _data_dir()
    record = object_identity.user_record(user_id, base_dir=base_dir)
    if record is None:
        return None
    refusals: list[str] = []
    if not record.active:
        refusals.append("the user is disabled (or their row does not parse)")
    account = None
    try:
        account = object_identity.member_account(user_id, record.account_id, base_dir=base_dir)
    except object_identity.AccountUnusableError as exc:
        refusals.append(f"their account cannot be used ({exc})")
    if account is not None and not account.active:
        refusals.append("their account is disabled")
    subject = _with_shared_records(_with_accessible_projects(object_permissions.PermissionSubject(
        user_id=user_id.strip(),
        account_id=record.account_id,
        roles=tuple(record.roles or ()),
        subscriptions=object_identity._current_subscriptions(record, account),
    )))
    identity: dict[str, Any] = {
        "found": True,
        "usable": not refusals,
        "refused_because": refusals,
        "identity_source": record.identity_source,
    }
    if refusals:
        identity["note"] = ("Every request from this person is refused before the policy is "
                            "read; the decision below is what the policy alone would say.")
    elif record.identity_source:
        identity["note"] = ("This person signs in through an identity source, which sends "
                            "their roles at sign-in; these are the roles this box holds. Ask "
                            "with 'subject' to check other roles.")
    return subject, identity


async def _handle_permissions_unshipped(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    """GET /permissions/unshipped: the rules in the active policy that no
    installed package ships (object_packages.unshipped_permission_rules).

    Read-only and admin-gated like the policy it describes. It exists
    because an upgrade removes only what it can prove a package shipped;
    everything else it leaves and reports once, in an install response
    that scrolls away. This is the same list, on demand, for the whole box.
    """
    gate_error = _permissions_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        report = object_packages.unshipped_permission_rules(
            roots=_package_roots(),
            base_dir=_data_dir(),
        )
    except (OSError, ValueError) as exc:
        await _send_policy_unavailable(send, headers, _policy_unavailable_error(exc))
        return

    await _send_json(send, {"status": "ok", **report})


async def _handle_permissions_audit(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    gate_error = _permissions_gate_error(headers)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        entries = object_permission_audit.get_permission_audit(
            _data_dir(),
            limit=limit,
            action=_optional_query_text(query, "action"),
            object_id=_optional_query_text(query, "object_id"),
            collection=_optional_query_text(query, "collection"),
            allowed=_optional_query_bool(query, "allowed"),
            enforced=_optional_query_bool(query, "enforced"),
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not read permission audit: {exc}"},
            status=500,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "entries": entries,
            "count": len(entries),
        },
    )


async def _handle_events(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Events API requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            since = None
            if "since" in query:
                since = _query_int(query, "since", minimum=0)
            limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
            offset = _query_int(query, "offset", default=0, minimum=0)
            events = object_events.list_events(
                event_type=_optional_query_text(query, "event_type"),
                since=since,
                base_dir=_data_dir(),
                limit=limit,
                offset=offset,
            )
        except (object_events.InvalidEventTypeError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not read events: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", **events})
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            event = object_events.publish_event(
                _required_payload_text(payload, "event_type"),
                payload=payload.get("payload", {}),
                source=_payload_text(payload, "source", "api"),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
                keep_count=_event_keep_count(),
                keep_seconds=_event_keep_seconds(),
            )
        except (object_events.InvalidEventTypeError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not publish event: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "event": event}, status=201)
        return

    if method == "DELETE":
        try:
            keep_count = _event_retention_query_int(
                query,
                "keep_count",
                default=_event_keep_count(),
                maximum=object_events.MAX_EVENT_KEEP_COUNT,
            )
            keep_seconds = _event_retention_query_int(
                query,
                "keep_seconds",
                default=_event_keep_seconds(),
            )
            result = object_events.prune_events(
                base_dir=_data_dir(),
                keep_count=keep_count,
                keep_seconds=keep_seconds,
            )
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not prune events: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "retention": result})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_event_subscriptions(
    send,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Events API requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
            offset = _query_int(query, "offset", default=0, minimum=0)
            subscriptions = object_events.list_subscriptions(
                event_type=_optional_query_text(query, "event_type"),
                base_dir=_data_dir(),
                limit=limit,
                offset=offset,
            )
        except (object_events.InvalidEventTypeError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not read event subscriptions: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", **subscriptions})
        return

    if method == "POST":
        try:
            payload = _parse_json_body(body)
            subscription = object_events.subscribe_event(
                _required_payload_text(payload, "event_type"),
                subscriber_id=_optional_payload_text(payload, "subscriber_id"),
                callback_url=_payload_text(payload, "callback_url", ""),
                actor=_record_change_actor(headers),
                base_dir=_data_dir(),
            )
        except (
            object_events.InvalidEventTypeError,
            object_events.InvalidSubscriberIdError,
            ValueError,
        ) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not save event subscription: {exc}"},
                status=500,
            )
            return

        await _send_json(send, {"status": "ok", "subscription": subscription}, status=201)
        return

    if method == "DELETE":
        try:
            subscription = object_events.delete_subscription(
                _required_query_text(query, "event_type"),
                _required_query_text(query, "subscriber_id"),
                base_dir=_data_dir(),
            )
        except (
            object_events.InvalidEventTypeError,
            object_events.InvalidSubscriberIdError,
            ValueError,
        ) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        except object_events.SubscriptionNotFoundError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
            return
        except OSError as exc:
            await _send_json(
                send,
                {"status": "error", "error": f"Could not delete event subscription: {exc}"},
                status=500,
            )
            return

        await _send_json(
            send,
            {
                "status": "ok",
                "deleted": True,
                "subscription": subscription,
            },
        )
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_event_deliveries(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(headers, f"Events API requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        event_limit = _query_int(query, "event_limit", default=10, minimum=0, maximum=1000)
        deliveries = object_events.list_event_deliveries(
            event_type=_optional_query_text(query, "event_type"),
            delivery_status=_optional_query_text(query, "delivery_status"),
            pending=_optional_query_bool(query, "pending"),
            include_callback_url=_optional_query_bool(query, "include_callback_url") is True,
            include_events=_optional_query_bool(query, "include_events") is True,
            event_limit=event_limit,
            base_dir=_data_dir(),
            limit=limit,
            offset=offset,
        )
    except (object_events.InvalidEventTypeError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not read event deliveries: {exc}"},
            status=500,
        )
        return

    await _send_json(send, {"status": "ok", **deliveries})


async def _handle_packages(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Package listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        packages = object_packages.with_install_state(
            _list_all_packages(), base_dir=_data_dir())
    except object_packages.InvalidPackageManifestError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "packages": packages,
            "count": len(packages),
        },
    )


async def _handle_package(
    send,
    method: str,
    package_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Package detail requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        dry_run = _optional_query_bool(query, "dry_run") is True
        if dry_run:
            plan = object_packages.dry_run_package(
                package_id,
                root=_root_for_package(package_id),
                base_dir=_data_dir(),
            )
            change = object_package_changes.append_package_change(
                package_id=package_id,
                action="dry_run",
                package_version=plan["package"].get("version"),
                actor=_record_change_actor(headers),
                details=object_package_changes.dry_run_change_details(plan),
                base_dir=_data_dir(),
            )
            payload = {
                "status": "ok",
                "dry_run": plan,
                "change": change,
            }
        else:
            payload = {
                "status": "ok",
                "package": object_packages.get_package(
                    package_id,
                    root=_root_for_package(package_id),
                ),
                "provenance": object_packages.package_status(
                    package_id,
                    root=_root_for_package(package_id),
                    base_dir=_data_dir(),
                    object_roots=get_base_object_roots(),
                ),
            }
    except object_packages.InvalidPackageIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_packages.PackageNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_packages.InvalidPackageManifestError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    except object_package_changes.InvalidPackageChangeError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": f"Could not record package change: {exc}"}, status=500)
        return

    await _send_json(send, payload)


async def _handle_package_install(
    send,
    method: str,
    package_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Package installs require {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if not _env_enabled(PACKAGE_INSTALLS_ENABLED_ENV):
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Package installs are disabled. Set {PACKAGE_INSTALLS_ENABLED_ENV}=true.",
            },
            status=403,
        )
        return

    plan = None
    requested_change = None

    try:
        payload = _parse_json_body(body)
        allow_replace = _optional_payload_bool(payload, "allow_replace") is True
        reused_restore_point = _reused_restore_point(payload)
        plan = object_packages.dry_run_package(
            package_id,
            root=_root_for_package(package_id),
            base_dir=_data_dir(),
        )
        requested_change = object_package_changes.append_package_change(
            package_id=package_id,
            action="install_requested",
            package_version=plan["package"].get("version"),
            actor=_record_change_actor(headers),
            details=object_package_changes.dry_run_change_details(plan),
            base_dir=_data_dir(),
        )

        restore_point: dict[str, Any] | None = None

        def create_restore_point(_: Mapping[str, Any]) -> dict[str, Any]:
            nonlocal restore_point
            if reused_restore_point is not None:
                restore_point = dict(reused_restore_point)
                return restore_point
            summary = object_backup.create_runtime_restore_point(
                f"package-{package_id}",
                data_dir=_data_dir(),
            )
            restore_point = _backup_summary_payload(summary)
            return restore_point

        install_result = object_packages.install_package(
            package_id,
            root=_root_for_package(package_id),
            base_dir=_data_dir(),
            object_roots=get_base_object_roots(),
            allow_replace=allow_replace,
            before_write=create_restore_point,
        )
        restore_point = install_result.get("restore_point", restore_point)
        installed_change = object_package_changes.append_package_change(
            package_id=package_id,
            action="installed",
            package_version=install_result["package"].get("version"),
            actor=_record_change_actor(headers),
            details=_package_change_details(install_result, restore_point=restore_point),
            base_dir=_data_dir(),
        )
    except _RestorePointUnavailableError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=409)
        return
    except object_packages.InvalidPackageIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_packages.PackageNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_packages.PackageInstallError as exc:
        failed_change = _try_append_package_install_failure(
            package_id=package_id,
            plan=plan,
            headers=headers,
            error=str(exc),
        )
        changes = _package_install_changes(requested_change, failed=failed_change)
        await _send_json(
            send,
            {
                "status": "error",
                "error": str(exc),
                "changes": changes,
            },
            status=409,
        )
        return
    except object_packages.InvalidPackageManifestError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    except object_package_changes.InvalidPackageChangeError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        failed_change = _try_append_package_install_failure(
            package_id=package_id,
            plan=plan,
            headers=headers,
            error=str(exc),
        )
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Package install failed: {exc}",
                "changes": _package_install_changes(requested_change, failed=failed_change),
            },
            status=500,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "install": install_result,
            "changes": {
                "requested": requested_change,
                "installed": installed_change,
            },
            "restore_point": restore_point,
        },
        status=201,
    )


async def _handle_package_restore(
    send,
    method: str,
    package_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Package restore requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if not _env_enabled(PACKAGE_RESTORE_ENABLED_ENV):
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Package restore is disabled. Set {PACKAGE_RESTORE_ENABLED_ENV}=true.",
            },
            status=403,
        )
        return

    if object_replication.configured():
        # A restore writes records files as raw bytes; a follower's copies are
        # the primary's to change. Refused before anything is read.
        await _send_json(send, _follower_refusal("restore on the primary"), status=409)
        return
    if _replication_not_primary_here():
        # A fenced box (state.json is not the primary's): the same, before anything is read.
        await _send_json(send, _not_primary_refusal(_held_or_not_primary(
            object_replication_journal.RESTORE_NOT_PRIMARY_MESSAGE))[1], status=409)
        return

    from_change: dict[str, Any] | None = None
    restore_point: dict[str, Any] | None = None
    preview = False

    try:
        payload = _parse_json_body(body)
        preview = isinstance(payload, dict) and payload.get("preview") is True
        if not preview and _required_payload_text(payload, "confirm") != "restore-runtime":
            raise ValueError("Request JSON field 'confirm' must be 'restore-runtime'")
        change_id = _required_payload_text(payload, "change_id")
        from_change = object_package_changes.get_package_change(
            package_id,
            change_id,
            base_dir=_data_dir(),
        )
        if from_change is None:
            await _send_json(
                send,
                {"status": "error", "error": f"Package change not found: {change_id}"},
                status=404,
            )
            return

        restore_point = _restore_point_from_package_change(from_change)

        # The policy difference comes first, and the apply must present the
        # digest of the one the operator saw (step one is preview: true).
        # Fail closed: if it cannot be computed, nothing is restored.
        try:
            # Off the event loop: a switch to dron-1 counts owners' losses
            # on the live rows.
            policy_diff = await asyncio.to_thread(
                object_policy_diff.restore_policy_diff,
                restore_point["path"], _data_dir(), prune=True,
            )
        except object_policy_diff.PolicyDiffError as exc:
            raise _PackageRestoreRefused(
                f"Package restore refused: the policy difference cannot be computed ({exc})",
                {},
            ) from exc
        policy_diff_hash = object_policy_diff.policy_diff_hash(
            policy_diff, package_id=package_id, change_id=change_id,
        )
        policy_fields = {
            "policy_diff": policy_diff,
            "policy_diff_hash": policy_diff_hash,
            "policy_diff_text": object_policy_diff.format_policy_diff(policy_diff),
        }
        if preview:
            await _send_json(
                send,
                {
                    "status": "ok",
                    "preview": True,
                    "package_id": package_id,
                    "restore_point": restore_point,
                    "from_change": from_change,
                    **policy_fields,
                },
            )
            return
        presented_hash = payload.get("policy_diff_hash")
        if presented_hash is None and policy_diff["changed"]:
            raise _PackageRestoreRefused(
                "Package restore changes the permission policy"
                + (" and LOOSENS it" if policy_diff["loosens"] else "")
                + ": preview it ({\"preview\": true}) and send back its policy_diff_hash",
                policy_fields,
            )
        if presented_hash is not None and presented_hash != policy_diff_hash:
            raise _PackageRestoreRefused(
                "Package restore refused: the policy difference is not the one previewed "
                "(the policy or the snapshot changed since); preview it again",
                policy_fields,
            )

        def still_the_previewed_difference() -> None:
            # Under the policy writers' lock, held until the restore's last
            # write: a policy saved since the difference above was computed
            # (another worker's PUT, an install) refuses the restore rather
            # than being overwritten by one confirmed against another file.
            again = object_policy_diff.restore_policy_diff(
                restore_point["path"], _data_dir(), prune=True)
            if object_policy_diff.policy_diff_hash(
                    again, package_id=package_id, change_id=change_id) != policy_diff_hash:
                raise _PackageRestoreRefused(
                    "Package restore refused: the permission policy changed while it was being "
                    "restored; preview it again",
                    policy_fields,
                )

        restored_files: list[tuple[str, bytes | None, bytes | None]] = []
        # Off the event loop: it waits for the policy writers' lock.
        restore_summary = await asyncio.to_thread(
            object_backup.restore_runtime_backup,
            restore_point["path"],
            objects_dir=_primary_objects_dir(),
            data_dir=_data_dir(),
            overwrite=True,
            prune_extra=True,
            # A rollback of the runtime, not of the record of who did what,
            # of who may sign in, nor of the histories: the restore is added
            # to them below instead.
            preserve=object_backup.is_package_restore_preserved,
            on_change=lambda name, before, after: restored_files.append((name, before, after)),
            policy_check=still_the_previewed_difference,
        )
        history = _record_package_restore_history(
            restored_files,
            package_id=package_id,
            from_change=from_change,
            restore_point=restore_point,
            actor=_record_change_actor(headers),
        )
        requested_change = object_package_changes.append_package_change(
            package_id=package_id,
            action="restore_requested",
            package_version=from_change.get("package_version"),
            actor=_record_change_actor(headers),
            details=_package_restore_change_details(
                from_change,
                restore_point,
                restore=restore_summary.to_dict(),
                history=history,
                policy_diff=policy_diff,
                policy_diff_hash=policy_diff_hash,
            ),
            base_dir=_data_dir(),
        )
        rolled_back_change = object_package_changes.append_package_change(
            package_id=package_id,
            action="rolled_back",
            package_version=from_change.get("package_version"),
            actor=_record_change_actor(headers),
            details=_package_restore_change_details(
                from_change,
                restore_point,
                restore=restore_summary.to_dict(),
                history=history,
                policy_diff=policy_diff,
                policy_diff_hash=policy_diff_hash,
            ),
            base_dir=_data_dir(),
        )
    except (object_packages.InvalidPackageIdError, object_package_changes.InvalidPackageChangeError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except _PackageRestoreRefused as exc:
        # A preview writes nothing, its refusals included.
        failed_change = None if preview else _try_append_package_restore_failure(
            package_id=package_id,
            from_change=from_change,
            restore_point=restore_point,
            headers=headers,
            error=str(exc),
        )
        await _send_json(
            send,
            {
                "status": "error",
                "error": str(exc),
                **exc.fields,
                "changes": _package_restore_changes(failed=failed_change),
            },
            status=409,
        )
        return
    except (ValueError, object_backup.BackupRestoreError) as exc:
        if preview:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        failed_change = _try_append_package_restore_failure(
            package_id=package_id,
            from_change=from_change,
            restore_point=restore_point,
            headers=headers,
            error=str(exc),
        )
        await _send_json(
            send,
            {
                "status": "error",
                "error": str(exc),
                "changes": _package_restore_changes(failed=failed_change),
            },
            status=400,
        )
        return
    except OSError as exc:
        if preview:
            await _send_json(
                send, {"status": "error", "error": f"Package restore preview failed: {exc}"}, status=500,
            )
            return
        failed_change = _try_append_package_restore_failure(
            package_id=package_id,
            from_change=from_change,
            restore_point=restore_point,
            headers=headers,
            error=str(exc),
        )
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Package restore failed: {exc}",
                "changes": _package_restore_changes(failed=failed_change),
            },
            status=500,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "restore": restore_summary.to_dict(),
            "restore_point": restore_point,
            "from_change": from_change,
            "history": history,
            "policy_diff": policy_diff,
            "policy_diff_hash": policy_diff_hash,
            "changes": {
                "requested": requested_change,
                "rolled_back": rolled_back_change,
            },
        },
    )


async def _handle_package_changes(
    send,
    method: str,
    package_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Package change history requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        changes = object_package_changes.list_package_changes(
            package_id,
            base_dir=_data_dir(),
            limit=limit,
            offset=offset,
        )
    except object_packages.InvalidPackageIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", **changes})


class _RestorePointUnavailableError(Exception):
    """A named restore point does not exist or is not a readable backup."""


def _reused_restore_point(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Resolve the optional install ``restore_point`` (an existing backup id).

    Returns the restore-point record in the same shape a fresh archive
    produces, or None when the field is absent. Malformed ids raise
    ValueError (400); a missing or unreadable archive raises
    _RestorePointUnavailableError (409). Nothing is written either way.
    """
    if "restore_point" not in payload:
        return None
    backup_id = payload["restore_point"]
    if not isinstance(backup_id, str) or not object_backup_index.validate_backup_id(backup_id):
        raise ValueError(
            "Request JSON field 'restore_point' must be a backup id from GET /admin/backups"
        )
    path = object_backup_index.backup_path(backup_id, data_dir=_data_dir())
    if not path.is_file():
        raise _RestorePointUnavailableError(f"Backup not found: {backup_id}")
    manifest: Any = None
    try:
        # The manifest is the first archive member, so this reads only its head.
        with tarfile.open(path, "r:*") as archive:
            first = archive.next()
            if first is not None and first.name == object_backup.MANIFEST_NAME:
                handle = archive.extractfile(first)
                if handle is not None:
                    manifest = json.loads(handle.read().decode("utf-8"))
    except (tarfile.TarError, OSError, ValueError):
        manifest = None
    if not isinstance(manifest, dict):
        raise _RestorePointUnavailableError(f"Backup is not a readable runtime backup: {backup_id}")
    warnings = manifest.get("warnings")
    return {
        "path": str(path),
        "format_version": manifest.get("format_version"),
        "created_at": manifest.get("created_at"),
        "files": manifest.get("files"),
        "bytes": manifest.get("bytes"),
        "warnings": list(warnings) if isinstance(warnings, list) else [],
    }


def _backup_summary_payload(summary: object_backup.BackupSummary) -> dict[str, Any]:
    return {
        "path": summary.path,
        "format_version": summary.format_version,
        "created_at": summary.created_at,
        "files": summary.files,
        "bytes": summary.bytes,
        "warnings": summary.warnings,
    }


def _package_change_details(
    plan: Mapping[str, Any],
    *,
    restore_point: Mapping[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    details = object_package_changes.dry_run_change_details(plan)
    if restore_point is not None:
        details["restore_point"] = dict(restore_point)
    if error:
        details["error"] = error
    return details


def _try_append_package_install_failure(
    *,
    package_id: str,
    plan: Mapping[str, Any] | None,
    headers: dict[str, str],
    error: str,
) -> dict[str, Any] | None:
    failed_details: dict[str, Any] = {"error": error}
    failed_version = None
    if plan is not None:
        failed_details = _package_change_details(plan, error=error)
        failed_version = plan["package"].get("version")

    try:
        return object_package_changes.append_package_change(
            package_id=package_id,
            action="failed",
            package_version=failed_version,
            actor=_record_change_actor(headers),
            message=error,
            details=failed_details,
            base_dir=_data_dir(),
        )
    except Exception:
        return None


def _package_install_changes(
    requested_change: Mapping[str, Any] | None,
    *,
    failed: Mapping[str, Any] | None = None,
) -> dict[str, Any | None]:
    changes: dict[str, Any | None] = {}
    if requested_change is not None:
        changes["requested"] = dict(requested_change)
    changes["failed"] = dict(failed) if failed is not None else None
    return changes


def _restore_point_from_package_change(change: Mapping[str, Any]) -> dict[str, Any]:
    details = change.get("details")
    if not isinstance(details, Mapping):
        raise object_backup.BackupRestoreError("Package change has no restore point details")

    restore_point = details.get("restore_point")
    if not isinstance(restore_point, Mapping):
        raise object_backup.BackupRestoreError("Package change has no restore point")

    restore_path = restore_point.get("path")
    if not isinstance(restore_path, str) or not restore_path.strip() or "\x00" in restore_path:
        raise object_backup.BackupRestoreError("Package restore point path is not safe")

    candidate = Path(restore_path)
    allowed_root = Path(
        os.environ.get(object_backup.BACKUPS_DIR_ENV)
        or (Path(_data_dir()) / object_backup.BACKUPS_DIR)
    )
    resolved_candidate = candidate.resolve(strict=False)
    resolved_allowed = allowed_root.resolve(strict=False)
    try:
        resolved_candidate.relative_to(resolved_allowed)
    except ValueError as exc:
        raise object_backup.BackupRestoreError(
            "Package restore point is outside the configured backup directory"
        ) from exc

    payload = dict(restore_point)
    payload["path"] = str(candidate)
    return payload


def _package_restore_change_details(
    from_change: Mapping[str, Any],
    restore_point: Mapping[str, Any],
    *,
    restore: Mapping[str, Any] | None = None,
    history: Mapping[str, Any] | None = None,
    policy_diff: Mapping[str, Any] | None = None,
    policy_diff_hash: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "from_change": {
            "change_id": from_change.get("change_id"),
            "timestamp": from_change.get("timestamp"),
            "action": from_change.get("action"),
            "package_version": from_change.get("package_version"),
        },
        "restore_mode": "runtime_snapshot",
        "restore_point": dict(restore_point),
    }
    if restore is not None:
        details["restore"] = dict(restore)
    if history is not None:
        details["history"] = dict(history)
    if policy_diff is not None:
        details["policy_diff"] = dict(policy_diff)
        details["policy_diff_hash"] = policy_diff_hash
    if error:
        details["error"] = error
    return details


class _PackageRestoreRefused(ValueError):
    """A package restore refused over its policy difference (409)."""

    def __init__(self, message: str, fields: Mapping[str, Any]):
        super().__init__(message)
        self.fields = dict(fields)


_RESTORE_HISTORY_MAX_ERRORS = 20


def _record_package_restore_history(
    restored_files: list[tuple[str, bytes | None, bytes | None]],
    *,
    package_id: str,
    from_change: Mapping[str, Any],
    restore_point: Mapping[str, Any],
    actor: str,
) -> dict[str, Any]:
    """Add a package restore to the per-object histories it changed.

    The restore keeps every history as it is on disk
    (object_backup.HISTORY_DATA_DIRS); this appends what the restore itself
    did, as the edit, rollback and destroy routes would have: who, when and
    from which snapshot. An object source it replaced or removed is saved
    as a version first when no version holds it, so nothing the rollback
    overwrote is lost. Entries are additive and best effort, like the
    routes' own change logs (the runtime is already restored); each one
    that cannot be written is counted and named in ``errors``.
    """
    data_dir = Path(_data_dir())
    objects_dir = Path(_primary_objects_dir())
    correlation_id = object_correlation.current_correlation_id()
    change_id = str(from_change.get("change_id") or "")
    message = f"Package restore: {package_id} rolled back to before change {change_id}"
    before_message = f"Before package restore: {package_id} (change {change_id})"
    restore_ref = {
        "package_id": package_id,
        "from_change_id": change_id,
        "restore_point": Path(str(restore_point.get("path") or "")).name,
    }
    counts = {
        "source_versions": 0,
        "source_changes": 0,
        "schema_versions": 0,
        "record_changes": 0,
        "file_changes": 0,
    }
    errors: list[str] = []
    failed = 0
    versions: object_versions.VersionManager | None = None
    schema_versions: object_schema_versions.SchemaVersionManager | None = None

    for name, before, after in restored_files:
        parts = PurePosixPath(name).parts
        try:
            if parts[0] == "objects":
                try:
                    object_id = object_namespace.object_id_from_path(
                        objects_dir.joinpath(*parts[1:]), objects_dir,
                    )
                except ValueError:
                    continue  # not an object source (a helper or data file)
                versions = versions or object_versions.VersionManager(data_dir)
                before_text = before.decode("utf-8") if before is not None else None
                after_text = after.decode("utf-8") if after is not None else None
                from_version: int | None = None
                if before_text is not None:
                    latest = versions.get_version(object_id)
                    if latest is None or latest["content"] != before_text:
                        from_version = versions.save_version(
                            object_id, before_text, actor, before_message, correlation_id,
                        )
                        counts["source_versions"] += 1
                    else:
                        from_version = int(latest["version_id"])
                if after_text is not None:
                    version_id = versions.save_version(
                        object_id, after_text, actor, message, correlation_id,
                    )
                    counts["source_versions"] += 1
                    action = "source_rollback" if before_text is not None else "source_create"
                else:
                    assert from_version is not None
                    version_id, action, from_version = from_version, "source_destroy", None
                object_source_changes.append_source_change(
                    object_id=object_id,
                    action=action,
                    version_id=version_id,
                    from_version_id=from_version,
                    actor=actor,
                    message=message,
                    correlation_id=correlation_id,
                    details={"package_restore": restore_ref},
                    base_dir=data_dir,
                )
                counts["source_changes"] += 1
            elif parts[:2] == ("data", "schemas") and len(parts) == 3 and parts[2].endswith(".json"):
                schema = parts[2][: -len(".json")]
                schema_versions = schema_versions or object_schema_versions.SchemaVersionManager(data_dir)
                latest = schema_versions.get_version(schema)
                if before is not None and (latest is None or latest["content"] != before.decode("utf-8")):
                    schema_versions.save_version(schema, before.decode("utf-8"), actor, before_message)
                    counts["schema_versions"] += 1
                if after is not None:
                    schema_versions.save_version(schema, after.decode("utf-8"), actor, message)
                    counts["schema_versions"] += 1
            elif (
                parts[:2] == ("data", "collections")
                and len(parts) == 4
                and parts[3] == "records.tsv"
            ):
                collection = parts[2]
                before_rows = object_backup_index._parse_tsv_by_id(before)
                after_rows = object_backup_index._parse_tsv_by_id(after)
                for record_id in sorted(set(before_rows) | set(after_rows)):
                    old_row = before_rows.get(record_id)
                    new_row = after_rows.get(record_id)
                    if old_row == new_row:
                        continue
                    action = "create" if old_row is None else "delete" if new_row is None else "update"
                    try:
                        object_record_changes.append_record_change(
                            collection=collection,
                            record_id=record_id,
                            action=action,
                            before=old_row,
                            after=new_row,
                            actor=actor,
                            message=message,
                            correlation_id=correlation_id,
                            base_dir=data_dir,
                        )
                        counts["record_changes"] += 1
                    except Exception as exc:  # one bad row must not hide the rest
                        failed += 1
                        if len(errors) < _RESTORE_HISTORY_MAX_ERRORS:
                            errors.append(f"{name} {record_id}: {exc}")
            elif parts[:2] == ("data", "files") and len(parts) >= 4:
                object_file_changes.append_file_change(
                    object_id=parts[2],
                    action=(
                        "file_delete" if after is None
                        else "file_create" if before is None
                        else "file_update"
                    ),
                    file_name="/".join(parts[3:]),
                    file_size=len(after) if after is not None else None,
                    actor=actor,
                    message=message,
                    correlation_id=correlation_id,
                    details={"package_restore": restore_ref},
                    base_dir=data_dir,
                )
                counts["file_changes"] += 1
        except Exception as exc:  # additive and best effort: see docstring
            failed += 1
            if len(errors) < _RESTORE_HISTORY_MAX_ERRORS:
                errors.append(f"{name}: {exc}")

    return {**counts, "failed": failed, "errors": errors}


def _try_append_package_restore_failure(
    *,
    package_id: str,
    from_change: Mapping[str, Any] | None,
    restore_point: Mapping[str, Any] | None,
    headers: dict[str, str],
    error: str,
) -> dict[str, Any] | None:
    details: dict[str, Any] = {"error": error}
    package_version = None
    if from_change is not None:
        package_version = from_change.get("package_version")
        details = _package_restore_change_details(
            from_change,
            restore_point or {},
            error=error,
        )

    try:
        return object_package_changes.append_package_change(
            package_id=package_id,
            action="failed",
            package_version=package_version,
            actor=_record_change_actor(headers),
            message=error,
            details=details,
            base_dir=_data_dir(),
        )
    except Exception:
        return None


def _package_restore_changes(
    *,
    failed: Mapping[str, Any] | None = None,
) -> dict[str, Any | None]:
    return {"failed": dict(failed) if failed is not None else None}


async def _handle_object_get(
    send,
    object_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in this server"},
            status=400,
        )
        return

    if _is_sensitive_get(query) and not _caller_owns_user_object(object_id, headers):
        gate_error = _admin_token_gate_error(
            headers,
            f"Object introspection requires {ADMIN_TOKEN_ENV}.",
        )
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return

    if query.get("versions") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.VERSIONS,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_versions_get(send, object_id, query)
        return

    if "version" in query:
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.VERSIONS,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_version_get(send, object_id, query)
        return

    if query.get("state") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.STATE,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_state_get(send, object_id)
        return

    if query.get("logs") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.LOGS,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_logs_get(send, object_id, query)
        return

    if query.get("source_changes") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.SOURCE,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_source_changes_get(send, object_id, query)
        return

    if query.get("changes") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.SOURCE,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_changes_get(send, object_id, query)
        return

    if query.get("files") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.FILES,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_files_get(send, object_id)
        return

    if "file" in query:
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.FILES,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_file_get(send, object_id, query)
        return

    if query.get("schedules") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.STATE,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_schedules_get(send, object_id)
        return

    if query.get("metadata") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.READ,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_metadata_get(send, object_id)
        return

    if query.get("source") == "true":
        if await _send_permission_denied_if_needed(
            send,
            headers,
            object_permissions.SOURCE,
            object_id=object_id,
            method="GET",
        ):
            return
        await _handle_object_source_get(send, object_id)
        return

    await _execute_object_method(
        send,
        object_id,
        "GET",
        query,
        headers,
        permission_action=object_permissions.EXECUTE,
    )


async def _handle_object_source_get(send, object_id: str) -> None:
    try:
        source = object_source.get_object_source(object_id)
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "source": source,
        },
    )


async def _handle_object_state_get(send, object_id: str) -> None:
    try:
        _ensure_object_source_exists(object_id)
        state = object_state.get_object_state(object_id, base_dir=_data_dir())
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "state": state,
        },
    )


async def _handle_object_schedules_get(send, object_id: str) -> None:
    """The owner's view of their object's self-scheduled methods."""
    tasks = await asyncio.to_thread(
        object_schedule.list_object_tasks, object_id, base_dir=_data_dir()
    )
    await _send_json(
        send, {"status": "ok", "object_id": object_id, "schedules": tasks}
    )


async def _handle_object_metadata_get(send, object_id: str) -> None:
    # Off the event loop: the summary reads every retained log file to count
    # it, and that read waits (up to 2 s) for the log writer's lock while a
    # rotation holds it. On the loop, that stalled every other request.
    base_dir = _data_dir()
    try:
        metadata = await asyncio.to_thread(
            object_metadata.get_object_metadata, object_id, base_dir=base_dir
        )
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "metadata": metadata,
        },
    )


async def _handle_object_logs_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    """Serve ``?logs=true``: oldest first by default, newest with ``tail=N``.

    The default (``limit`` and ``offset``) pages through the log in time
    order from the oldest retained entry. It used to be storage order (the
    active file first), so after a rotation ``limit=N`` was neither the
    oldest nor the newest rows; one damaged archive failed it; and a row
    being written came back with null fields. ``tail`` is the read a log viewer wants -- the newest N, oldest to
    newest within the page, with ``offset`` paging backwards -- and it reads
    only as much of the history as the page needs, off the event loop.
    No total is returned: counting would mean decompressing every rotated
    file, which is the cost tail exists to avoid.
    """
    if query.get("tail") is not None:
        await _handle_object_logs_tail_get(send, object_id, query)
        return
    try:
        _ensure_object_source_exists(object_id)
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0, maximum=LOG_OFFSET_MAX)
        base_dir = _data_dir()
        page = await asyncio.to_thread(
            object_logs.read_object_logs,
            object_id,
            base_dir=base_dir,
            level=query.get("level"),
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    payload = {
        "status": "ok",
        "object_id": object_id,
        "logs": page.entries,
        "count": len(page.entries),
    }
    if page.unreadable_files:
        payload["unreadable_files"] = page.unreadable_files
    await _send_json(send, payload)


async def _handle_object_logs_tail_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    try:
        _ensure_object_source_exists(object_id)
        if query.get("limit") is not None:
            raise ValueError("Query parameters 'tail' and 'limit' cannot be combined")
        tail = _query_int(query, "tail", minimum=1, maximum=object_logs.TAIL_MAX)
        offset = _query_int(query, "offset", default=0, minimum=0, maximum=LOG_OFFSET_MAX)
        base_dir = _data_dir()
        result = await asyncio.to_thread(
            object_logs.tail_object_logs,
            object_id,
            base_dir=base_dir,
            tail=tail,
            offset=offset,
            level=query.get("level"),
        )
    except (ValueError, InvalidObjectIdError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    payload = {
        "status": "ok",
        "object_id": object_id,
        "logs": result.entries,
        "count": len(result.entries),
        "order": "oldest_first",
        "tail": tail,
        "offset": offset,
        "has_more": result.has_more,
        "next_offset": offset + tail if result.has_more else None,
        "newest_entry_id": result.newest_entry_id,
        "newest_timestamp": result.newest_timestamp,
    }
    if result.unreadable_files:
        payload["unreadable_files"] = result.unreadable_files
    await _send_json(send, payload)


async def _handle_object_source_changes_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    try:
        _ensure_object_source_exists(object_id)
        limit = _query_int(
            query,
            "limit",
            default=100,
            minimum=1,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        offset = _query_int(
            query,
            "offset",
            default=0,
            minimum=0,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        payload = object_source_changes.list_source_changes(
            object_id,
            base_dir=_data_dir(),
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(send, {"status": "ok", **payload})


async def _handle_object_changes_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    try:
        _ensure_object_source_exists(object_id)
        limit = _query_int(
            query,
            "limit",
            default=100,
            minimum=1,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        offset = _query_int(
            query,
            "offset",
            default=0,
            minimum=0,
            maximum=object_source_changes.MAX_CHANGE_LIMIT,
        )
        payload = _object_changes_payload(object_id, query, limit=limit, offset=offset)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_file_changes.InvalidFileChangeError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not list object changes: {exc}"},
            status=500,
        )
        return

    await _send_json(send, {"status": "ok", **payload})


def _object_changes_payload(
    object_id: str,
    query: dict[str, str],
    *,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    kind = _admin_change_kind_filter(query)
    if kind not in {None, "source", "file"}:
        raise ValueError("Object changes only support kind=source or kind=file")

    entries: list[dict[str, Any]] = []
    if kind in {None, "source"}:
        entries.extend(_source_admin_changes(object_id=object_id))
    if kind in {None, "file"}:
        entries.extend(
            _file_admin_changes(
                object_id=object_id,
                file_name=_admin_change_file_filter(query),
            )
        )

    entries = _sort_admin_changes(entries)
    total = len(entries)
    window = entries[offset:offset + limit]
    return {
        "object_id": object_id,
        "changes": window,
        "count": len(window),
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(window) < total,
    }


def _admin_changes_payload(
    query: dict[str, str],
    *,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    kind = _admin_change_kind_filter(query)
    object_id = _admin_change_object_filter(query)
    collection = _admin_change_collection_filter(query)
    record_id = _admin_change_record_filter(query)
    package_id = _admin_change_package_filter(query)
    file_name = _admin_change_file_filter(query)

    entries: list[dict[str, Any]] = []
    if kind in {None, "source"}:
        entries.extend(_source_admin_changes(object_id=object_id))
    if kind in {None, "file"}:
        entries.extend(_file_admin_changes(object_id=object_id, file_name=file_name))
    if kind in {None, "record"}:
        entries.extend(_record_admin_changes(collection=collection, record_id=record_id))
    if kind in {None, "package"}:
        entries.extend(_package_admin_changes(package_id=package_id))

    entries = [
        entry
        for entry in entries
        if _admin_change_matches(
            entry,
            object_id=object_id,
            collection=collection,
            record_id=record_id,
            package_id=package_id,
            file_name=file_name,
        )
    ]
    entries = _sort_admin_changes(entries)
    total = len(entries)
    window = entries[offset:offset + limit]
    return {
        "changes": window,
        "count": len(window),
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(window) < total,
        "filters": {
            "kind": kind,
            "object_id": object_id,
            "collection": collection,
            "record_id": record_id,
            "package_id": package_id,
            "file": file_name,
        },
    }


def _source_admin_changes(object_id: str | None = None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for candidate in _admin_change_object_ids(
        object_source_changes.SOURCE_CHANGES_DIR,
        object_id=object_id,
    ):
        payload = object_source_changes.list_source_changes(
            candidate,
            base_dir=_data_dir(),
            limit=object_source_changes.MAX_CHANGE_LIMIT,
        )
        changes.extend(_normalize_source_admin_change(change) for change in payload["changes"])
    return changes


def _file_admin_changes(
    object_id: str | None = None,
    file_name: str | None = None,
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for candidate in _admin_change_object_ids(
        object_file_changes.FILE_CHANGES_DIR,
        object_id=object_id,
    ):
        payload = object_file_changes.list_file_changes(
            candidate,
            file_name=file_name,
            base_dir=_data_dir(),
            limit=object_file_changes.MAX_CHANGE_LIMIT,
        )
        changes.extend(_normalize_file_admin_change(change) for change in payload["changes"])
    return changes


def _record_admin_changes(
    collection: str | None = None,
    record_id: str | None = None,
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for candidate in _admin_change_collections(collection=collection):
        payload = object_record_changes.list_record_changes(
            candidate,
            record_id=record_id,
            base_dir=_data_dir(),
            limit=object_record_changes.MAX_CHANGE_LIMIT,
        )
        changes.extend(_normalize_record_admin_change(change) for change in payload["changes"])
    return changes


def _package_admin_changes(package_id: str | None = None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for candidate in _admin_change_package_ids(package_id=package_id):
        payload = object_package_changes.list_package_changes(
            candidate,
            base_dir=_data_dir(),
            limit=object_package_changes.MAX_CHANGE_LIMIT,
        )
        changes.extend(_normalize_package_admin_change(change) for change in payload["changes"])
    return changes


def _admin_change_object_ids(
    change_dir: str,
    *,
    object_id: str | None,
) -> list[str]:
    if object_id is not None:
        if not validate_object_id(object_id):
            raise InvalidObjectIdError(f"Invalid object ID: {object_id}")
        return [object_id]

    root = Path(_data_dir()) / change_dir
    if not root.exists():
        return []
    if not root.is_dir():
        raise OSError(f"Change root is not a directory: {root}")
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and validate_object_id(path.name)
    )


def _admin_change_collections(*, collection: str | None) -> list[str]:
    if collection is not None:
        if not object_collections.validate_collection_name(collection):
            raise object_collections.InvalidCollectionNameError(
                f"Invalid collection name: {collection}"
            )
        return [collection]

    root = Path(_data_dir()) / object_record_changes.RECORD_CHANGES_DIR
    if not root.exists():
        return []
    if not root.is_dir():
        raise OSError(f"Change root is not a directory: {root}")
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and object_collections.validate_collection_name(path.name)
    )


def _admin_change_package_ids(*, package_id: str | None) -> list[str]:
    if package_id is not None:
        if not object_packages.validate_package_id(package_id):
            raise object_packages.InvalidPackageIdError(f"Invalid package id: {package_id}")
        return [package_id]

    root = Path(_data_dir()) / object_package_changes.PACKAGE_CHANGES_DIR
    if not root.exists():
        return []
    if not root.is_dir():
        raise OSError(f"Change root is not a directory: {root}")
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and object_packages.validate_package_id(path.name)
    )


def _admin_change_kind_filter(query: dict[str, str]) -> str | None:
    kind = _optional_query_text(query, "kind")
    if kind is None:
        return None
    if kind not in ADMIN_CHANGE_KINDS:
        allowed = ", ".join(sorted(ADMIN_CHANGE_KINDS))
        raise ValueError(f"Query parameter 'kind' must be one of: {allowed}")
    return kind


def _admin_change_object_filter(query: dict[str, str]) -> str | None:
    object_id = _optional_query_text(query, "object_id")
    if object_id is not None and not validate_object_id(object_id):
        raise InvalidObjectIdError(f"Invalid object ID: {object_id}")
    return object_id


def _admin_change_collection_filter(query: dict[str, str]) -> str | None:
    collection = _optional_query_text(query, "collection")
    if collection is not None and not object_collections.validate_collection_name(collection):
        raise object_collections.InvalidCollectionNameError(
            f"Invalid collection name: {collection}"
        )
    return collection


def _admin_change_record_filter(query: dict[str, str]) -> str | None:
    record_id = _optional_query_text(query, "record_id")
    if record_id is not None and not object_records.validate_record_id(record_id):
        raise object_records.InvalidRecordIdError(f"Invalid record id: {record_id}")
    return record_id


def _admin_change_package_filter(query: dict[str, str]) -> str | None:
    package_id = _optional_query_text(query, "package_id")
    if package_id is not None and not object_packages.validate_package_id(package_id):
        raise object_packages.InvalidPackageIdError(f"Invalid package id: {package_id}")
    return package_id


def _admin_change_file_filter(query: dict[str, str]) -> str | None:
    file_name = _optional_query_text(query, "file")
    if file_name is None:
        return None
    if "\x00" in file_name or file_name.startswith("/") or ".." in file_name:
        raise object_file_changes.InvalidFileChangeError(f"Invalid file name: {file_name!r}")
    path = Path(file_name)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise object_file_changes.InvalidFileChangeError(f"Invalid file name: {file_name!r}")
    return path.as_posix()


def _admin_change_matches(
    entry: dict[str, Any],
    *,
    object_id: str | None,
    collection: str | None,
    record_id: str | None,
    package_id: str | None,
    file_name: str | None,
) -> bool:
    target = entry.get("target", {})
    if not isinstance(target, dict):
        return False
    if object_id is not None and target.get("object_id") != object_id:
        return False
    if collection is not None and target.get("collection") != collection:
        return False
    if record_id is not None and target.get("record_id") != record_id:
        return False
    if package_id is not None and target.get("package_id") != package_id:
        return False
    if file_name is not None and target.get("file_name") != file_name:
        return False
    return True


def _sort_admin_changes(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        entries,
        key=lambda entry: (
            str(entry.get("timestamp") or ""),
            str(entry.get("change_id") or ""),
        ),
        reverse=True,
    )


def _normalize_source_admin_change(change: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "source",
        "change_id": change.get("change_id"),
        "timestamp": change.get("timestamp"),
        "action": change.get("action"),
        "actor": change.get("actor"),
        "summary": change.get("message") or _source_change_summary(change),
        "correlation_id": change.get("correlation_id"),
        "target": {
            "object_id": change.get("object_id"),
            "version_id": change.get("version_id"),
            "from_version_id": change.get("from_version_id"),
        },
        "change": dict(change),
    }


def _normalize_file_admin_change(change: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "file",
        "change_id": change.get("change_id"),
        "timestamp": change.get("timestamp"),
        "action": change.get("action"),
        "actor": change.get("actor"),
        "summary": change.get("message") or _file_change_summary(change),
        "correlation_id": change.get("correlation_id"),
        "target": {
            "object_id": change.get("object_id"),
            "file_name": change.get("file_name"),
            "file_size": change.get("file_size"),
        },
        "change": dict(change),
    }


def _normalize_record_admin_change(change: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "record",
        "change_id": change.get("change_id"),
        "timestamp": change.get("timestamp"),
        "action": change.get("action"),
        "actor": change.get("actor"),
        "summary": change.get("message") or _record_change_summary(change),
        "correlation_id": change.get("correlation_id"),
        "target": {
            "collection": change.get("collection"),
            "record_id": change.get("record_id"),
            "changed_fields": change.get("changed_fields", []),
        },
        "change": dict(change),
    }


def _normalize_package_admin_change(change: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "kind": "package",
        "change_id": change.get("change_id"),
        "timestamp": change.get("timestamp"),
        "action": change.get("action"),
        "actor": change.get("actor"),
        "summary": change.get("message") or _package_change_summary(change),
        "correlation_id": change.get("correlation_id"),
        "target": {
            "package_id": change.get("package_id"),
            "package_version": change.get("package_version"),
        },
        "change": dict(change),
    }


def _source_change_summary(change: Mapping[str, Any]) -> str:
    return f"{change.get('action', 'source_change')} {change.get('object_id', '')}".strip()


def _file_change_summary(change: Mapping[str, Any]) -> str:
    return f"{change.get('action', 'file_change')} {change.get('file_name', '')}".strip()


def _record_change_summary(change: Mapping[str, Any]) -> str:
    return (
        f"{change.get('action', 'record_change')} "
        f"{change.get('collection', '')}/{change.get('record_id', '')}"
    ).strip()


def _package_change_summary(change: Mapping[str, Any]) -> str:
    return f"{change.get('action', 'package_change')} {change.get('package_id', '')}".strip()


async def _handle_object_files_get(send, object_id: str) -> None:
    try:
        _ensure_object_source_exists(object_id)
        files = object_files.list_object_files(object_id, base_dir=_data_dir())
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not read object files: {exc}"},
            status=500,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "files": files,
            "count": len(files),
        },
    )


async def _handle_object_file_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    filename = query.get("file", "")
    try:
        _ensure_object_source_exists(object_id)
        content, metadata = object_files.read_object_file(
            object_id,
            filename,
            base_dir=_data_dir(),
        )
    except object_files.InvalidObjectFilenameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_files.ObjectFileNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not read object file: {exc}"},
            status=500,
        )
        return

    content_type, _ = mimetypes.guess_type(metadata["name"])
    if content_type is None:
        content_type = "application/octet-stream"

    disposition = "inline" if content_type.startswith("image/") else "attachment"
    download_name = _download_filename(metadata["name"])
    await _send_response(
        send,
        status=200,
        headers=[
            ("content-type", content_type),
            ("content-length", str(len(content))),
            ("content-disposition", f'{disposition}; filename="{download_name}"'),
        ],
        body=content,
    )


async def _handle_object_versions_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    try:
        _ensure_object_source_exists(object_id)
        limit = _query_int(query, "limit", default=10, minimum=1, maximum=100)
        versions = _version_manager().get_history(object_id, limit=limit)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "versions": versions,
            "count": len(versions),
        },
    )


async def _handle_object_version_get(
    send,
    object_id: str,
    query: dict[str, str],
) -> None:
    try:
        _ensure_object_source_exists(object_id)
        version_id = _query_int(query, "version", minimum=1)
        version = _version_manager().get_version(object_id, version_id)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    if version is None:
        await _send_json(
            send,
            {"status": "error", "error": f"Version {version_id} not found for object {object_id}"},
            status=404,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "version": version,
        },
    )


async def _handle_object_post(
    send,
    object_id: str,
    body: bytes,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in this server"},
            status=400,
        )
        return

    try:
        payload = _parse_post_payload(body, query, headers)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    if payload.get("action") == "rollback":
        # "rollback" is in _OBJECT_OWNER_ONLY_POST_ACTIONS, so the router
        # cannot have admitted a grantee whose JSON body says it; this is
        # the same answer for a body the router could not read (a form).
        if _foreign_user_object(object_id, headers):
            # A grantee's POST share runs the object's POST method; it is
            # never a source write. The stranger's answer, not the 403 the
            # source gate would give (which says the object is there).
            await _send_foreign_user_object_not_found(send, object_id)
            return
        await _handle_object_rollback_post(send, object_id, payload, headers)
        return

    await _execute_object_method(
        send,
        object_id,
        "POST",
        payload,
        headers,
        permission_action=object_permissions.EXECUTE,
    )


async def _handle_object_body_method(
    send,
    object_id: str,
    method: str,
    body: bytes,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in this server"},
            status=400,
        )
        return

    try:
        if body.strip() and _is_form_content_type(headers):
            payload: dict[str, Any] = _form_fields_payload(body)
        elif body.strip() and _is_multipart_content_type(headers):
            payload = object_multipart.parse_multipart(body, headers.get("content-type", ""))
        elif body.strip():
            payload = _parse_json_body(body)
        else:
            payload = dict(query)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    permission_action = object_permissions.EXECUTE
    if method == "PUT":
        permission_action = object_permissions.UPDATE
    elif method == "DELETE":
        permission_action = object_permissions.DELETE

    await _execute_object_method(
        send,
        object_id,
        method,
        payload,
        headers,
        permission_action=permission_action,
        shares_query=query.get("shares") == "true",
    )


async def _handle_object_rollback_post(
    send,
    object_id: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> None:
    gate_error = _object_source_write_gate_error(headers, object_id)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.SOURCE,
        object_id=object_id,
        method="POST",
    ):
        return

    try:
        version_id = _payload_int(payload, "version_id", minimum=1)
        author = _source_author(payload, headers)
        message = _payload_text(payload, "message", f"Rollback to version {version_id}")
        correlation_id = object_correlation.current_correlation_id()
        new_version_id = object_source.rollback_object_source(
            object_id=object_id,
            to_version=version_id,
            author=author,
            message=message,
            version_manager=_version_manager(),
            correlation_id=correlation_id,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_versions.VersionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    object_handlers.invalidate()

    await _send_json(
        send,
        {
            "status": "ok",
            "message": f"Rolled back to version {version_id}",
            "version_id": version_id,
            "new_version_id": new_version_id,
            "object_id": object_id,
            "correlation_id": object_correlation.current_correlation_id(),
        },
    )
    _append_source_change_log(
        object_id,
        action="source_rollback",
        version_id=new_version_id,
        from_version_id=version_id,
        actor=author,
        message=message,
        correlation_id=correlation_id,
    )


async def _handle_object_source_put(
    send,
    object_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in this server"},
            status=400,
        )
        return

    gate_error = _object_source_write_gate_error(headers, object_id)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.SOURCE,
        object_id=object_id,
        method="PUT",
    ):
        return

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    code = payload.get("code")
    if not isinstance(code, str):
        await _send_json(
            send,
            {"status": "error", "error": "Request JSON field 'code' must be a string"},
            status=400,
        )
        return

    author = _source_author(payload, headers)
    message = _payload_text(payload, "message", "Updated via API")
    correlation_id = object_correlation.current_correlation_id()

    try:
        version_id = object_source.update_object_source(
            object_id=object_id,
            new_code=code,
            author=author,
            message=message,
            version_manager=_version_manager(),
            correlation_id=correlation_id,
        )
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    object_handlers.invalidate()

    methods, method_warnings = object_source.source_method_report(code)
    await _send_json(
        send,
        {
            "status": "ok",
            "message": f"Code updated to version {version_id}",
            "version_id": version_id,
            "object_id": object_id,
            "methods": methods,
            "warnings": method_warnings,
            "correlation_id": object_correlation.current_correlation_id(),
        },
    )
    _append_source_change_log(
        object_id,
        action="source_update",
        version_id=version_id,
        actor=author,
        message=message,
        correlation_id=correlation_id,
    )


async def _handle_object_destroy(
    send,
    object_id: str,
    headers: dict[str, str],
) -> None:
    """DELETE /objects/{id}?destroy=true: remove the source, never execute it.

    Same gates as the source PUT. Versions, state and logs are kept.
    """
    if "@" in object_id:
        await _send_json(
            send,
            {"status": "error", "error": "Station routing is not available in this server"},
            status=400,
        )
        return

    gate_error = _object_source_write_gate_error(headers, object_id)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.SOURCE,
        object_id=object_id,
        method="DELETE",
    ):
        return

    author = _source_actor_from_headers(headers)
    message = "Destroyed via API"
    correlation_id = object_correlation.current_correlation_id()
    # The id its shares are kept under, read while the file is still there:
    # the request may spell it another way (u_01_book; u_1_BOOK where the
    # filesystem ignores case).
    shared_as = _user_object_disk_id(object_id)

    try:
        version_id = object_source.destroy_object_source(
            object_id=object_id,
            author=author,
            message=message,
            version_manager=_version_manager(),
            correlation_id=correlation_id,
        )
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return

    object_handlers.invalidate()
    # What the object scheduled for itself (_schedule) goes with it; a
    # package's declared schedules stay with the package.
    unscheduled = object_schedule.remove_object_tasks(object_id, base_dir=_data_dir())
    # So do its shares, whether or not sharing is switched on right now: an
    # object created later under this name must not be born shared.
    if shared_as is not None:
        try:
            object_user_shares.remove_object(
                shared_as, actor=author, correlation_id=correlation_id, base_dir=_data_dir())
        except (OSError, ValueError) as exc:
            print(
                f"object server: shares of destroyed {object_id!r} were not removed "
                f"({type(exc).__name__})",
                file=sys.stderr,
                flush=True,
            )

    await _send_json(
        send,
        {
            "status": "ok",
            "message": f"Object destroyed: {object_id}",
            "unscheduled": unscheduled,
            "object_id": object_id,
            "version_id": version_id,
            "correlation_id": correlation_id,
        },
    )
    _append_source_change_log(
        object_id,
        action="source_destroy",
        version_id=version_id,
        actor=author,
        message=message,
        correlation_id=correlation_id,
    )


def _share_actor(headers: dict[str, str]) -> str:
    """Who a share's audit row says made the change: the owner's user id,
    or the operator (with the admin session's user id when there is one)."""
    if not _is_admin_caller(headers):
        return _numeric_caller_user_id(headers) or "unknown"
    name = _source_actor_from_headers(headers)
    return "operator" if name == "api" else f"operator:{name}"


async def _handle_object_shares(
    send,
    method: str,
    object_id: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    """GET / PUT / DELETE /objects/{id}?shares=true: a user object's share
    list, for its owner and the operator (docs/user-object-sharing.md).

    The router has already answered everybody else the stranger's 404, a
    grantee included, so a share is never passed on by the person holding
    it. The owner rule is asked again here all the same: this handler is the
    only writer of the store, and what it writes opens an object.

    Reached only for a user object, and with sharing switched off only for
    GET and DELETE (the router): reading and revoking, never granting.

    The id must be the object's one true spelling: the name of its source
    file as it is on disk (_user_object_disk_id). `u_01_book` names the
    same file as `u_1_book`, and so does `u_1_BOOK` on a filesystem that
    ignores case; shares kept under either alias were invisible in the
    owner's list of `u_1_book` and outlived its destroy.
    """
    if _foreign_user_object(object_id, headers) or parse_user_object_id(object_id) is None:
        await _send_foreign_user_object_not_found(send, object_id)
        return
    canonical = _user_object_disk_id(object_id)
    if canonical is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Object not found: {object_id}",
                "correlation_id": object_correlation.current_correlation_id(),
            },
            status=404,
        )
        return
    if canonical != object_id:
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Shares are kept under the object's own id: use {canonical}.",
            },
            status=400,
        )
        return
    if method not in {"GET", "PUT", "DELETE"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if method == "PUT" and not _env_enabled(USER_OBJECT_SHARING_ENV):
        # The router does not send a PUT here with sharing off; this is the
        # only writer of the store, so it does not rely on that.
        await _send_json(
            send,
            {"status": "error",
             "error": f"Sharing user objects is disabled ({USER_OBJECT_SHARING_ENV})."},
            status=403,
        )
        return
    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.SHARE,
        object_id=object_id,
        method=method,
    ):
        return

    base_dir = _data_dir()
    try:
        # Only an object that exists is shared: a share written ahead of
        # the object would be waiting for whatever is created under the name.
        _ensure_object_source_exists(object_id)
        if method == "PUT":
            payload = _parse_json_body(body)
            share = object_user_shares.grant(
                object_id,
                payload.get("user_id"),
                payload.get("methods"),
                actor=_share_actor(headers),
                correlation_id=object_correlation.current_correlation_id(),
                base_dir=base_dir,
            )
            # Destroy removes the source, then the shares. A grant that
            # checked before the first and wrote after the second would be
            # waiting for the next object of this name: look again.
            try:
                _ensure_object_source_exists(object_id)
            except object_source.ObjectSourceNotFoundError:
                object_user_shares.remove_object(
                    object_id, actor=_share_actor(headers),
                    correlation_id=object_correlation.current_correlation_id(),
                    base_dir=base_dir)
                raise
            answer: dict[str, Any] = {"share": share}
        elif method == "DELETE":
            payload = _parse_json_body(body)
            revoked = object_user_shares.revoke(
                object_id,
                payload.get("user_id", query.get("user_id")),
                actor=_share_actor(headers),
                correlation_id=object_correlation.current_correlation_id(),
                base_dir=base_dir,
            )
            answer = {"revoked": revoked}
        else:
            answer = {"history": object_user_shares.history(object_id, base_dir=base_dir)}
        shares = object_user_shares.list_shares(object_id, base_dir=base_dir)
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_user_shares.ShareLimitError as exc:
        await _send_json(
            send,
            {"status": "error", "error": str(exc), "limit": "user_object_share_grantees"},
            status=403,
        )
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError:
        await _send_json(
            send,
            {"status": "error", "error": "The share list could not be read; nothing was changed."},
            status=500,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "object_id": object_id,
            "sharing_enabled": _env_enabled(USER_OBJECT_SHARING_ENV),
            **answer,
            "shares": shares,
        },
    )


async def _execute_object_method(
    send,
    object_id: str,
    method: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    permission_action: str,
    server_keys: tuple[str, ...] = (),
    shares_query: bool = False,
) -> None:
    # The owner rule before the gate, on every path that runs an object by
    # id, not only /objects/{id} (which already asked it). A site route,
    # a site_hosts home/404 object or a host prefix naming a user namespace
    # went straight to the gate, and a wide allow rule let user2 run
    # user1's object through a route user2 wrote. A non-owner now gets
    # exactly the 404 /objects/{id} gives them. The one exception is the
    # owner's own share list (object_user_shares): a user it names, for a
    # method it names. Asked here as well as in the /objects/{id} router so
    # a site route to a shared object gives a grantee the same answer.
    if _foreign_user_object(object_id, headers) and not _share_admits(object_id, headers, method):
        await _send_foreign_user_object_not_found(send, object_id)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        permission_action,
        object_id=object_id,
        method=method,
    ):
        return

    if method in ("POST", "PUT", "DELETE") and object_replication.configured():
        # A follower runs objects for reading only. A GET still runs; a write
        # it attempts to a followed collection is refused where it happens.
        await _send_json(send, _follower_refusal(
            f"it runs objects for reading only; send {method} to the primary"), status=409)
        return

    # Fairness: a user object counts against its OWNER's cap before it takes
    # a slot from the shared pool, so one customer's flood is refused with a
    # 429 aimed at that customer and never fills the pool for everyone else.
    # System and package objects (admin code) are not capped per user.
    user_token = None
    parsed_owner = object_namespace.parse_user_object_id(object_id)
    if parsed_owner is not None and not _is_admin_caller(headers):
        user_limit = _max_concurrent_executions_per_user()
        user_token = _user_execution_limiter.try_acquire(str(parsed_owner[0]), user_limit)
        if user_token is None:
            await _send_json(
                send,
                {
                    "status": "error",
                    "error": (
                        f"Too many concurrent executions for user {parsed_owner[0]}"
                    ),
                    "limit": "user_object_executions",
                    "max_concurrent": user_limit,
                    "retry_after": USER_EXECUTION_RETRY_AFTER_SECONDS,
                },
                status=429,
                headers=[("retry-after", str(USER_EXECUTION_RETRY_AFTER_SECONDS))],
            )
            return

    execution_limit = _max_concurrent_executions()
    execution_token = _execution_limiter.try_acquire(execution_limit)
    if execution_token is None:
        if user_token is not None:
            user_token.release()
        await _send_capacity_error(
            send,
            limit_name="object_executions",
            max_concurrent=execution_limit,
        )
        return

    # A user object answering somebody who is not its owner -- a user it is
    # shared with, or the operator -- is one person's code answering
    # another person's browser on this box's origin. See
    # _user_object_payload and _user_object_response_headers.
    serves_other = parsed_owner is not None and not _caller_owns_user_object(object_id, headers)
    if parsed_owner is not None:
        payload = _user_object_payload(payload, server_keys, serves_other=serves_other)

    request_payload = _payload_with_identity(payload, headers)
    if serves_other:
        # One customer's code is not told another person's address.
        request_payload["_client_ip"] = None
    execution_request = object_execution.ObjectExecutionRequest(
        object_id=object_id,
        method=method,
        payload=request_payload,
        correlation_id=object_correlation.current_correlation_id(),
    )
    timeout_seconds = _object_timeout_seconds()

    try:
        if object_sandbox.is_user_code(object_id):
            # User code: its own sandboxed worker, never in-process, the warm
            # pool or the spawn path; off the event loop while it runs.
            result = await asyncio.to_thread(
                object_execution.execute_python_object_subprocess,
                execution_request,
                timeout_seconds=timeout_seconds or object_sandbox.default_timeout_seconds(),
            )
        elif timeout_seconds > 0 and not _object_runs_in_process(object_id):
            pool = await _get_worker_pool()
            if pool is not None:
                result = await pool.execute(
                    execution_request,
                    timeout_seconds=timeout_seconds,
                )
            else:
                result = object_execution.execute_python_object_subprocess(
                    execution_request,
                    timeout_seconds=timeout_seconds,
                )
        else:
            result = object_execution.execute_object(_runtime, execution_request)
        _append_execution_log(result)
    finally:
        execution_token.release()
        if user_token is not None:
            user_token.release()

    if result.ok:
        try:
            response = _normalize_object_response(result.result)
        except _UnencodableObjectResult as exc:
            # The object returned a value JSON cannot hold: the same 500 the
            # warm-pool worker gives, and one log line with the object id
            # and the type only -- never the value.
            print(
                f"object server: {object_id!r} returned a value that is not JSON ({exc.type_name})",
                file=sys.stderr,
                flush=True,
            )
            result = dataclasses.replace(
                result,
                ok=False,
                result=None,
                error=object_execution.ObjectExecutionError(
                    type=object_execution.WORKER_ERROR_TYPE, message=str(exc), traceback=""
                ),
            )
        else:
            status, response_headers, response_body = response
            if parsed_owner is not None:
                response_headers = _user_object_response_headers(
                    response_headers, serves_other=serves_other)
            await _send_response(send, status=status, headers=response_headers, body=response_body)
            return

    _append_ops_execution_error(object_id, method, result, headers)
    if _object_policy_unreadable(result.error):
        await _send_policy_unavailable(send, headers, result.error.message or "")
        return
    if _object_evidence_fenced(result.error):
        await _send_json(send, {"status": "error", "error": _EVIDENCE_FENCED_ANSWER,
                                "code": "forbidden"}, status=403)
        return
    if _object_row_refused(result.error):
        # The same 403 the record API gives a write outside a require rule.
        # A fixed text: the exception's message is not passed on.
        await _send_json(send, {"status": "error", "error": _ROW_REFUSED_ANSWER, "code": "forbidden"},
                         status=403)
        return
    if _follower_write_refused(result.error) and (
            object_replication.configured() or _replication_not_primary_here()):
        # The object (in any worker or process) tried to write a collection
        # this box follows, or any replicated one on a fenced box: the same
        # 409 the record API gives.
        if object_replication.configured():
            await _send_json(send, _follower_refusal(
                "the object tried to write a collection it holds read-only; write to the "
                "primary"), status=409)
        else:
            await _send_json(send, _not_primary_refusal(
                object_replication_journal.NotPrimaryError(
                    "the object tried to write a replicated collection, and this box is not "
                    "the primary"))[1], status=409)
        return
    if (
        shares_query
        and method == "PUT"
        and parsed_owner is not None
        and not _env_enabled(USER_OBJECT_SHARING_ENV)
        and result.error is not None
        and result.error.type == MethodNotSupportedError.__name__
    ):
        # The caller meant the share route, which is off, and the object has
        # no PUT: "Method PUT not supported" would send them to the object's
        # code. Say what is off, with the status a disabled feature gets.
        await _send_json(
            send,
            {"status": "error",
             "error": f"Sharing user objects is disabled on this server; set "
                      f"{USER_OBJECT_SHARING_ENV}=true to turn it on."},
            status=403,
        )
        return
    if serves_other and not _is_admin_caller(headers) and result.error is not None:
        # An exception's text is the owner's data as much as the answer is:
        # `KeyError: '555-0101'`, a traceback line quoting a row. The user
        # an object is shared with gets the status and the correlation id;
        # the text is in the owner's logs (?logs=true) and the ops log.
        result = dataclasses.replace(
            result,
            error=dataclasses.replace(
                result.error, message="the object raised an error", traceback=""),
        )
    await _send_execution_error(send, result)


# Request keys only the server sets (the site router: _path, _cookies; the
# webhook route: _raw_body, _headers). _identity and _client_ip are
# overwritten for every object by _payload_with_identity.
_SERVER_PAYLOAD_KEYS = frozenset({"_path", "_cookies", "_raw_body", "_headers"})
# Cookies a user object neither reads nor sets, for any caller: the session
# is a credential, the visitor token must not be joined to a user
# (_object_visible_cookies), and `session_id` is the name older deployments
# and many apps in front of this server use for a session.
_USER_OBJECT_FORBIDDEN_COOKIES = frozenset({
    SESSION_COOKIE_NAME.lower(), object_analytics.VISITOR_COOKIE_NAME.lower(), "session_id",
})
# What a user object's answer may carry to somebody who is not its owner.
_USER_OBJECT_SHARED_RESPONSE_HEADERS = frozenset({
    "content-type", "cache-control", "content-language", "content-disposition",
})


def _user_object_payload(
    payload: dict[str, Any], server_keys: tuple[str, ...], *, serves_other: bool
) -> dict[str, Any]:
    """What a user object is told about the request, beyond the caller's own
    fields.

    A server-reserved key reaches it only when the route set it. On
    /objects/{id} the whole body is the caller's, so a user an object was
    shared with could send `_cookies`, `_path`, `_headers` or `_raw_body`
    and the owner's code had no way to tell them from the real thing.

    Cookies: never the session-shaped ones. And none at all when the caller
    is not the owner: a site route would otherwise hand the visitor's app
    cookies (a basket token, another app's preference) to code another
    customer wrote.
    """
    clean = {
        key: value for key, value in payload.items()
        if key not in _SERVER_PAYLOAD_KEYS or key in server_keys
    }
    if "_cookies" in clean:
        cookies = clean["_cookies"] if isinstance(clean["_cookies"], dict) and not serves_other else {}
        clean["_cookies"] = {
            name: value for name, value in cookies.items()
            if str(name).lower() not in _USER_OBJECT_FORBIDDEN_COOKIES
        }
    return clean


def _user_object_response_headers(
    headers: list[tuple[str, str]], *, serves_other: bool
) -> list[tuple[str, str]]:
    """A user object's response headers, as they may leave the server.

    For every caller, the owner included: no `set-cookie` naming the session
    cookie. An object that could set `dbbasic_session` could sign its
    visitor in as somebody the author chose (session fixation).

    For a caller who is not the owner (a user it is shared with, the
    operator looking at a customer's page): only the headers in
    _USER_OBJECT_SHARED_RESPONSE_HEADERS, so no cookie at all, no redirect
    and no policy header of the object's choosing; and the two headers
    /dav puts on an uploaded file for the same reason. The page is on this
    box's origin, where the viewer is signed in: without `sandbox` its
    script runs as the viewer and can read and change everything the
    viewer can. `sandbox` with no allowances gives the document an opaque
    origin and runs no script; JSON answers are unaffected.
    """
    kept: list[tuple[str, str]] = []
    cache_directives: list[str] = []
    for name, value in headers:
        lowered = name.lower()
        if lowered == "cache-control":
            cache_directives.extend(part.strip() for part in value.split(",") if part.strip())
            continue
        if lowered == "vary":
            continue
        if lowered == "set-cookie":
            cookie_name = value.split(";", 1)[0].split("=", 1)[0].strip().lower()
            if serves_other or cookie_name in _USER_OBJECT_FORBIDDEN_COOKIES:
                continue
        elif serves_other and lowered not in _USER_OBJECT_SHARED_RESPONSE_HEADERS:
            continue
        kept.append((name, value))
    # One URL, a different answer per caller (that is the whole of field
    # hiding), and the owner's is not sandboxed. A shared cache in front of
    # the box must never keep one caller's answer for the next: `private`
    # always, the object's own freshness directives kept, anything that
    # speaks to shared caches removed.
    freshness = [
        directive for directive in cache_directives
        if directive.split("=", 1)[0].strip().lower() not in {"public", "private", "s-maxage"}
    ]
    kept.append(("cache-control", ", ".join(["private", *freshness])))
    kept.append(("vary", "Cookie, Authorization"))
    if serves_other:
        kept.append(("x-content-type-options", "nosniff"))
        kept.append(("content-security-policy", "sandbox"))
    return kept


def _payload_with_identity(
    payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    subject, auth_method, device_name = _permission_identity_and_device(headers)
    request_payload = dict(payload)
    request_payload["_identity"] = {
        "user_id": subject.user_id,
        "account_id": subject.account_id,
        "roles": list(subject.roles),
        "subscriptions": list(subject.subscriptions),
        "auth_method": auth_method,
    }
    if device_name is not None:
        # Only for a device-token caller, and only from the server: the whole
        # _identity is replaced here, in the sandbox's composition
        # (_Session._payload) and in stored daemon payloads, so a body, user
        # code or a queue row cannot supply one.
        request_payload["_identity"]["device"] = {"name": device_name}
    # Always set, so a caller can never supply its own: the address this
    # request came from (_client_ip), or None outside an HTTP request.
    request_payload["_client_ip"] = _REQUEST_CLIENT_IP.get()
    return request_payload


def _list_objects_payload(
    owner_user_id: str | None = None, *, operator: bool = False
) -> dict[str, Any]:
    """Every object, or (owner_user_id given) that user's plus system ones
    and the ones other users share with them.

    Sharing adds keys only where a share exists, so a box with none answers
    as before: `shared_methods` on an object somebody shared with the caller
    (what they may call), `shared_with` on an object the caller owns, or for
    the operator any user object, that is shared (the grantee ids).
    """
    sources = iter_object_sources()
    shared_to_me: dict[str, list[str]] = {}
    shared_by: dict[str, list[str]] = {}
    if _env_enabled(USER_OBJECT_SHARING_ENV):
        if owner_user_id is not None:
            shared_to_me = object_user_shares.shared_with(owner_user_id, base_dir=_data_dir())
        if owner_user_id is not None or operator:
            shared_by = object_user_shares.all_shares(base_dir=_data_dir())
    if owner_user_id is not None:
        # A customer sees their own objects plus the system ones that said
        # they may be listed (LISTED = True); never the rest of the box.
        sources = [
            source
            for source in sources
            if _object_owner(source.object_id) == owner_user_id
            or source.object_id in shared_to_me
            or (
                _object_owner(source.object_id) == "system"
                and object_user_access.is_listed(source.path)
            )
        ]
    objects = []
    for source in sources:
        entry: dict[str, Any] = _object_source_payload(source)
        if source.object_id in shared_to_me:
            entry["shared_methods"] = shared_to_me[source.object_id]
        elif source.object_id in shared_by and (
            operator or _object_owner(source.object_id) == owner_user_id
        ):
            entry["shared_with"] = shared_by[source.object_id]
        objects.append(entry)
    return {
        "status": "ok",
        "objects": objects,
        "count": len(objects),
    }


async def _handle_objects_post(send, body: bytes, headers: dict[str, str]) -> None:
    admin_caller = _is_admin_caller(headers)
    user_id = None if admin_caller else _numeric_caller_user_id(headers)
    if user_id is None:
        gate_error = _source_write_gate_error(headers)
    else:
        gate_error = _user_source_write_gate_error(headers, None)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        payload = _parse_json_body(body)
        if user_id is None:
            object_id = _created_object_id(payload, headers)
        else:
            object_id = _user_created_object_id(payload, user_id)
    except PermissionError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=403)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    if await _send_permission_denied_if_needed(
        send,
        headers,
        object_permissions.SOURCE,
        object_id=object_id,
        method="POST",
    ):
        return

    code = payload.get("code")
    if not isinstance(code, str):
        await _send_json(
            send,
            {"status": "error", "error": "Request JSON field 'code' must be a string"},
            status=400,
        )
        return

    author = _source_author(payload, headers)
    message = _payload_text(payload, "message", "Created via API")
    correlation_id = object_correlation.current_correlation_id()

    try:
        version_id = object_source.create_object_source(
            object_id=object_id,
            code=code,
            author=author,
            message=message,
            version_manager=_version_manager(),
            correlation_id=correlation_id,
        )
    except InvalidObjectIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_source.ObjectSourceExistsError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=409)
        return
    except object_source.ObjectQuotaExceededError as exc:
        await _send_json(
            send,
            {"status": "error", "error": str(exc), "limit": "user_max_objects"},
            status=403,
        )
        return

    object_handlers.invalidate()

    _append_source_change_log(
        object_id,
        action="source_create",
        version_id=version_id,
        actor=author,
        message=message,
        correlation_id=correlation_id,
        details={"description": _payload_text(payload, "description", "")},
    )

    methods, method_warnings = object_source.source_method_report(code)
    await _send_json(
        send,
        {
            "status": "ok",
            "message": f"Object created: {object_id}",
            "object_id": object_id,
            "version_id": version_id,
            "methods": methods,
            "warnings": method_warnings,
            "correlation_id": object_correlation.current_correlation_id(),
        },
        status=201,
    )


USER_FILES_ENABLED_ENV = "DBBASIC_ENABLE_USER_FILES"
USER_FILES_QUOTA_ENV = "DBBASIC_USER_FILES_QUOTA_BYTES"
DEFAULT_USER_FILES_QUOTA = 104_857_600
USER_FILES_COLLECTION = "files"
_INLINE_CONTENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "text/plain"}
)


async def _handle_user_file_upload(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Accept one multipart upload; bytes to disk, metadata to the files collection.

    The metadata record is the authority: owner_id comes from the session
    (unspoofable), size and content type are measured server-side, and the
    create is permission-checked like any record write. Quotas count real
    bytes on disk.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not _env_enabled(USER_FILES_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"User files are disabled. Set {USER_FILES_ENABLED_ENV}=true."},
            status=403,
        )
        return
    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send, {"status": "error", "error": "File uploads require a signed-in session."}, status=401
        )
        return
    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    content_type = headers.get("content-type", "")
    if not object_multipart.is_multipart_content_type(content_type):
        await _send_json(
            send,
            {"status": "error", "error": "Upload must be multipart/form-data with a file field."},
            status=400,
        )
        return
    try:
        payload = object_multipart.parse_multipart(body, content_type)
    except object_multipart.InvalidMultipartError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    uploads = payload.get("_files") or {}
    upload = uploads.get("file") or next(iter(uploads.values()), None)
    if upload is None:
        await _send_json(
            send, {"status": "error", "error": "Upload needs a file form field."}, status=400
        )
        return

    content = base64.b64decode(upload.get("content_base64", ""))
    fields = {
        "description": str(payload.get("description") or "")[:300],
        "is_public": str(payload.get("is_public") or "false"),
    }
    if payload.get("project_id"):
        fields["project_id"] = str(payload["project_id"])
    # Polymorphic attachment: a file uploaded from a record's detail carries
    # the (parent_collection, parent_id) pair the attachments capability uses,
    # so any collection can hold files without a dedicated FK column. Set from
    # the upload form (the widget supplies them); owner_id stays session-set.
    for _pk in ("parent_collection", "parent_id"):
        if payload.get(_pk):
            fields[_pk] = str(payload[_pk])[:120]

    created = await _create_user_file(
        send,
        headers,
        owner_id=session.user_id,
        filename=upload.get("filename") or "unnamed",
        content=content,
        content_type=upload.get("content_type") or "application/octet-stream",
        fields=fields,
    )
    if created is None:
        return
    # The file as its uploader may read it, as every write answers.
    await _send_json(
        send,
        {"status": "ok", "file": created.answer, "url": f"/api/files/{created.record['id']}"},
        status=201,
    )


def _user_files_quota_error(owner_id: str, adding: int, freeing: int = 0) -> str | None:
    """The quota refusal for storing ``adding`` bytes (after ``freeing`` the
    bytes being replaced), or None when it fits. Counts bytes on disk."""
    quota = _env_int(USER_FILES_QUOTA_ENV, DEFAULT_USER_FILES_QUOTA)
    used = object_user_files.usage_bytes(owner_id, base_dir=_data_dir())
    total = used - freeing + adding
    if total > quota:
        return f"Storage quota exceeded: {total} of {quota} bytes."
    return None


async def _create_user_file(
    send,
    headers: dict[str, str],
    *,
    owner_id: str,
    filename: str,
    content: bytes,
    content_type: str,
    fields: dict[str, str] | None = None,
) -> _WriteDone | None:
    """Store one new file: quota, the metadata record through the write
    path (_gated_create, every step of a record create), then the bytes.

    Returns the write (its stored row, and the row as this caller may read
    it), or None when a response has already been sent. Shared by the
    multipart upload and WebDAV PUT/COPY, so the two ways in cannot drift
    apart on quota, gates or what a record holds.
    """
    quota_error = _user_files_quota_error(owner_id, len(content))
    if quota_error is not None:
        await _send_json(
            send,
            {"status": "error", "error": quota_error, "code": "quota_exceeded"},
            status=413,
        )
        return None

    file_id = object_ids.new_uuid4()
    record = {
        "id": file_id,
        "filename": filename[:255],
        "content_type": content_type or "application/octet-stream",
        "size": str(len(content)),
        "description": "",
        "is_public": "false",
        "owner_id": owner_id,
    }
    record.update(fields or {})

    outcome = await _gated_create(
        headers,
        collection=USER_FILES_COLLECTION,
        values=record,
        # The keys the caller chose: the upload's name, type and bytes, and
        # the form's fields. id, owner_id and the defaults are the server's.
        sent_fields=["filename", "content_type", "size", *(fields or {})],
        now=datetime.now(timezone.utc),
        # Kept difference: a file create publishes no change event, where a
        # record API create does.
        publish=False,
        storage_answers=_FILE_CREATE_STORAGE_ANSWERS,
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return None

    object_user_files.save_file(owner_id, file_id, content, base_dir=_data_dir())
    return outcome


def _share_target_record(collection: str, record_id: str) -> dict[str, str] | None:
    try:
        return object_records.get_collection_record(collection, record_id, base_dir=_data_dir())
    except (LookupError, ValueError, object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return None


async def _handle_share(send, method: str, query, body: bytes, headers: dict[str, str]) -> None:
    """List or create record-access grants.

    The authorization that a row_filter can't express: creating a grant is
    checked against the TARGET record's ownership (a cross-collection fact), so
    only the record's owner (or an admin) can share it. Grants are written here,
    server-side -- there is no create rule on record_shares, so this is the ONLY
    path that mints one. That's what keeps sharing from being self-serve
    privilege escalation.
    """
    subject = _permission_subject(headers)
    requester = subject.user_id
    if requester is None:
        await _send_json(send, {"status": "error", "error": "Sharing requires a signed-in session."}, status=401)
        return
    is_admin = "admin" in (subject.roles or ())

    if method == "GET":
        collection = str(query.get("collection") or "").strip()
        record_id = str(query.get("record_id") or "").strip()
        if not collection or not record_id:
            await _send_json(send, {"status": "error", "error": "collection and record_id are required."}, status=400)
            return
        target = _share_target_record(collection, record_id)
        if target is not None and not is_admin:
            fence = await _route_fence(send, headers)
            if fence is _FENCE_ANSWERED:
                return
            if fence is not None and not fence(collection, [target]):
                target = None  # a row a require fences the owner out of is not theirs to share
        if target is None:
            await _send_json(send, {"status": "error", "error": "Record not found."}, status=404)
            return
        if not is_admin and target.get("owner_id") != requester:
            await _send_json(send, {"status": "error", "error": "Only the record's owner can view its shares."}, status=403)
            return
        grants = [
            r for r in _read_records_or_empty(RECORD_SHARES_COLLECTION)
            if r.get("collection") == collection and r.get("record_id") == record_id
        ]
        await _send_json(send, {"status": "ok", "shares": grants})
        return

    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    payload = _parse_json_body(body) or {}
    collection = str(payload.get("collection") or "").strip()
    record_id = str(payload.get("record_id") or "").strip()
    grantee = str(payload.get("user_id") or "").strip()
    permission = "write" if str(payload.get("permission") or "read").strip() == "write" else "read"
    if not collection or not record_id or not grantee:
        await _send_json(send, {"status": "error", "error": "collection, record_id and user_id are required."}, status=400)
        return
    target = _share_target_record(collection, record_id)
    if target is not None and not is_admin:
        fence = await _route_fence(send, headers)
        if fence is _FENCE_ANSWERED:
            return
        if fence is not None and not fence(collection, [target]):
            target = None  # a row a require fences the owner out of is not theirs to share
    if target is None:
        await _send_json(send, {"status": "error", "error": "Record not found."}, status=404)
        return
    if not is_admin and target.get("owner_id") != requester:
        await _send_json(send, {"status": "error", "error": "Only the record's owner can share it."}, status=403)
        return
    grant = {
        "id": object_ids.new_uuid4(),
        "collection": collection,
        "record_id": record_id,
        "user_id": grantee,
        "permission": permission,
        "granted_by": requester,
    }
    try:
        # write-path: record_shares has no policy rules by design; the target-ownership check above is its only gate
        stored = object_records.create_collection_record(
            RECORD_SHARES_COLLECTION, grant, base_dir=_data_dir(),
            actor=_record_change_actor(headers), preserve_read_only=True,
        )
    except object_collections.CollectionNotFoundError:
        await _send_json(send, {"status": "error", "error": "The record_shares collection is not installed (app-share)."}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    await _send_json(send, {"status": "ok", "share": stored}, status=201)


async def _handle_share_revoke(send, method: str, grant_id: str, headers: dict[str, str]) -> None:
    """Revoke one grant. Authorized for the record's owner, the original
    granter, or an admin -- the same target-ownership check as creating one."""
    if method != "DELETE":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    subject = _permission_subject(headers)
    requester = subject.user_id
    if requester is None:
        await _send_json(send, {"status": "error", "error": "Sharing requires a signed-in session."}, status=401)
        return
    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.
    if not grant_id or "/" in grant_id:
        await _send_json(send, {"status": "error", "error": "Invalid grant id"}, status=400)
        return
    try:
        grant = object_records.get_collection_record(RECORD_SHARES_COLLECTION, grant_id, base_dir=_data_dir())
    except (LookupError, ValueError):
        grant = None
    if grant is None:
        await _send_json(send, {"status": "error", "error": "Grant not found."}, status=404)
        return
    is_admin = "admin" in (subject.roles or ())
    target = _share_target_record(grant.get("collection", ""), grant.get("record_id", ""))
    owns_target = target is not None and target.get("owner_id") == requester
    if not (is_admin or owns_target or grant.get("granted_by") == requester):
        await _send_json(send, {"status": "error", "error": "Not allowed to revoke this grant."}, status=403)
        return
    # The owner/granter/admin check above is this route's permission step:
    # record_shares has no policy rules by design, so the write path is told
    # both questions were asked. Everything after them is a delete like any
    # other (S30): the hook, the judged row, the locks, the change event.
    outcome = await _gated_delete(
        headers,
        collection=RECORD_SHARES_COLLECTION,
        record_id=grant_id,
        now=datetime.now(timezone.utc),
        existing=grant,
        collection_asked=True,
        row_asked=True,
        shape_answer=False,  # the route answers with no record
        storage_answers=_SHARE_REVOKE_STORAGE_ANSWERS,
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return
    await _send_json(send, {"status": "ok"})


async def _handle_user_file(
    send,
    method: str,
    file_id: str,
    headers: dict[str, str],
) -> None:
    """Serve or delete one file, authorized against its metadata record."""
    if not _env_enabled(USER_FILES_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"User files are disabled. Set {USER_FILES_ENABLED_ENV}=true."},
            status=403,
        )
        return
    if "/" in file_id or not file_id:
        await _send_json(send, {"status": "error", "error": "Invalid file id"}, status=400)
        return

    action = object_permissions.READ if method == "GET" else object_permissions.DELETE
    enforced = _permission_enforcement_enabled()
    # Under enforcement: the collection-level decision first, then a file the
    # caller may not touch answers exactly like a missing one (it answered
    # 403 for an existing id and 404 for a missing one).
    if not await _user_files_collection_allowed(send, headers, action, method=method):
        return

    try:
        record = object_records.get_collection_record(
            USER_FILES_COLLECTION, file_id, base_dir=_data_dir()
        )
    except (LookupError, ValueError):
        record = None

    if enforced and record is None:
        await _send_json(send, {"status": "error", "error": "File not found"}, status=404)
        return
    if not await _user_file_allowed(
        send, headers, action, record=record, method=method,
        deny_as_not_found="File not found" if enforced else None,
        collection_checked=True,
    ):
        return

    if record is None:
        await _send_json(send, {"status": "error", "error": "File not found"}, status=404)
        return
    owner_id = record.get("owner_id", "")

    if method == "GET":
        try:
            content = object_user_files.read_file(owner_id, file_id, base_dir=_data_dir())
        except (object_user_files.UserFileNotFoundError, object_user_files.InvalidUserFileError):
            await _send_json(send, {"status": "error", "error": "File bytes missing"}, status=404)
            return
        content_type = record.get("content_type") or "application/octet-stream"
        disposition = "inline" if content_type in _INLINE_CONTENT_TYPES else "attachment"
        filename = (record.get("filename") or "download").replace('"', "")
        await _send_bytes(
            send,
            content,
            content_type=content_type,
            extra_headers=[
                (b"content-disposition", f'{disposition}; filename="{filename}"'.encode("latin-1", "replace")),
                (b"x-content-type-options", b"nosniff"),
            ],
        )
        return

    if method == "DELETE":
        # A cross-origin DELETE that carries only the session cookie never
        # gets here: app() refuses it for every route (403 "Cross-origin
        # cookie request rejected") before any handler runs.
        if not await _remove_user_file(send, headers, record):
            return
        await _send_json(send, {"status": "ok", "deleted": True, "file_id": file_id})
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _user_files_collection_allowed(
    send, headers: dict[str, str], action: str, *, method: str
) -> bool:
    """The first question every way into someone's files asks, under
    enforcement: may this subject do `action` on the files collection at
    all? It is asked with no record, so the owner fallback cannot answer
    it -- the same question the record routes ask before they look a row
    up. Sends the refusal and returns False when not allowed.

    /api/files asked it and WebDAV did not, so under a policy with no rules
    a mounted folder still listed, served and deleted the owner's files
    that /api/files refused them.
    """
    if not _permission_enforcement_enabled():
        return True
    return await _collection_permission_check(
        send, headers, action, collection=USER_FILES_COLLECTION, method=method
    ) is not None


async def _user_file_allowed(
    send,
    headers: dict[str, str],
    action: str,
    *,
    record: dict[str, Any] | None,
    method: str,
    deny_as_not_found: str | None = None,
    collection_checked: bool = False,
) -> bool:
    """The permission decision for one file (a policy check, or the admin
    token when permission checks are off). Sends the refusal and returns
    False when not allowed.

    Asks the collection-level question first (_user_files_collection_allowed)
    unless the caller already did, for this action, before looking the file
    up (collection_checked=True)."""
    if not collection_checked and not await _user_files_collection_allowed(
        send, headers, action, method=method
    ):
        return False
    if _permission_checks_enabled():
        permission_check = await _collection_permission_check(
            send,
            headers,
            action,
            collection=USER_FILES_COLLECTION,
            method=method,
            record=record,
            deny_as_not_found=deny_as_not_found,
        )
        if permission_check is None:
            return False
        if permission_check["enforced"]:
            return True
    return not await _send_unenforced_gate_error(send, headers, f"Files require {ADMIN_TOKEN_ENV}.")


class _HeldResponse:
    """A `send` that keeps the response instead of sending it, for a caller
    that reuses a helper which answers the client itself but must report the
    outcome its own way."""

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: list[tuple[bytes, bytes]] = []
        self.body = b""

    async def __call__(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = list(message.get("headers") or [])
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    async def replay(self, send) -> None:
        await send({"type": "http.response.start", "status": self.status, "headers": self.headers})
        await send({"type": "http.response.body", "body": self.body})


async def _user_attachment_readable(
    headers: dict[str, str], record: dict[str, Any] | None
) -> "bool | _HeldResponse":
    """May this caller's chat turn read a file's bytes? The same decisions,
    in the same order, as GET /api/files/{id} under enforcement: with
    record=None the collection-level read (asked once, before any lookup,
    so the owner fallback cannot answer it), then with each record the file
    itself. The owner fallback alone therefore does not let a file out to
    an AI provider when the policy grants nothing on files.

    Returns True or False; or, when the decision could not be made (the
    policy is unreadable: 503), the held response for the caller to send.
    With enforcement off or in audit mode it is True: the chat route's own
    owner-only rule decides there, as it always has (the off-mode admin
    token gate of /api/files is for the raw file route, not a signed-in
    owner's chat). In audit mode the same two questions are still asked,
    so each decision, a would-be refusal included, is in the permission
    audit log (enforced: false) like every other audited decision; it used
    to return before asking, and an attachment left no audit entry.
    """
    if not _permission_checks_enabled():
        return True
    held = _HeldResponse()
    if not _permission_enforcement_enabled():
        await _collection_permission_check(
            held, headers, object_permissions.READ,
            collection=USER_FILES_COLLECTION, method="GET", record=record,
        )
        return True
    if record is None:
        allowed = await _user_files_collection_allowed(
            held, headers, object_permissions.READ, method="GET"
        )
    else:
        allowed = await _user_file_allowed(
            held, headers, object_permissions.READ, record=record, method="GET",
            deny_as_not_found="File not found", collection_checked=True,
        )
    if allowed:
        return True
    return held if held.status == 503 else False


async def _remove_user_file(send, headers: dict[str, str], record: dict[str, Any]) -> bool:
    """Delete a file's record through the write path, then its bytes. Sends
    the error and returns False when the files hook refuses the delete, or
    the record is gone or unreadable.

    The caller has already asked both permission questions through the
    files' own decision (_user_files_collection_allowed, _user_file_allowed),
    shared with the file reads. Kept difference: a file delete publishes no
    change event, where a record API delete does.
    """
    file_id = str(record.get("id") or "")
    outcome = await _gated_delete(
        headers,
        collection=USER_FILES_COLLECTION,
        record_id=file_id,
        now=datetime.now(timezone.utc),
        existing=record,
        collection_asked=True,
        row_asked=True,
        publish=False,
        shape_answer=False,
        storage_answers=_FILE_DELETE_STORAGE_ANSWERS,
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return False
    try:
        object_user_files.delete_file(str(record.get("owner_id") or ""), file_id, base_dir=_data_dir())
    except object_user_files.InvalidUserFileError:
        pass
    return True


# ---------------------------------------------------------------------------
# WebDAV: a person's files as a folder any desktop can mount (/dav/files/).
# The pure half (names, paths, XML, ranges) and the decisions behind it are in
# object_webdav.py. Every write goes through the same helpers as /api/files and
# the collection routes, so a file stored or renamed here passes the same
# quota, permission and hook gates.
# ---------------------------------------------------------------------------

WEBDAV_ENABLED_ENV = "DBBASIC_ENABLE_WEBDAV"
WEBDAV_MAX_FILE_BYTES_ENV = "DBBASIC_WEBDAV_MAX_FILE_BYTES"
# One PUT is read into memory whole, like every request here: this bounds it.
DEFAULT_WEBDAV_MAX_FILE_BYTES = 52_428_800
_WEBDAV_ALLOW = "OPTIONS, PROPFIND, PROPPATCH, GET, HEAD, PUT, DELETE, MOVE, COPY"
_WEBDAV_REALM = 'Basic realm="DBBASIC files", charset="UTF-8"'
# The verbs that read the caller's folder (to list it or find a file in it),
# and so need read on the files collection like the JSON list route does.
_WEBDAV_FOLDER_METHODS = frozenset({"PROPFIND", "PROPPATCH", "GET", "HEAD", "PUT", "DELETE", "MOVE", "COPY"})


def _webdav_enabled() -> bool:
    return _env_enabled(WEBDAV_ENABLED_ENV) and _env_enabled(USER_FILES_ENABLED_ENV)


def _webdav_body_limit(method: str, path: str) -> int | None:
    """A PUT under /dav/ is a whole file, so it may be bigger than the
    general request cap; everything else keeps that cap."""
    if method != "PUT" or not path.startswith(http_api_contract.WEBDAV_PATH + "/") or not _webdav_enabled():
        return None
    return max(_max_request_bytes(), _env_int(WEBDAV_MAX_FILE_BYTES_ENV, DEFAULT_WEBDAV_MAX_FILE_BYTES))


def _webdav_identity(headers: dict[str, str]) -> tuple[dict[str, str], str] | None:
    """(headers to authorize with, user id) for a request carrying an API key.

    Desktops speak HTTP Basic, so the key comes as the password (any user
    name). Only API keys are accepted, never an account password: a password
    here would be a second login with none of /identity/login's rate limits,
    and a key can be revoked alone. Cookies are dropped, not just ignored: a
    folder mounted by a desktop has none, and a browser's session cookie must
    not turn a cross-site PUT or DELETE into the signed-in user's.
    """
    authorization = headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    token = None
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        token = decoded.partition(":")[2]
    elif scheme.lower() in {"bearer", "token"}:
        token = value.strip()
    if not token or not token.startswith(object_api_keys.TOKEN_PREFIX):
        return None
    user_id = _resolve_api_key_user(token)
    if not user_id:
        return None
    dav_headers = {k: v for k, v in headers.items() if k not in {"authorization", "cookie"}}
    dav_headers["authorization"] = f"Bearer {token}"
    return dav_headers, user_id


def _webdav_timestamp(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _webdav_folder(dav_headers: dict[str, str], user_id: str) -> dict[str, object_webdav.DavFile]:
    """The caller's own files, as the folder shows them (name -> file).

    Own files only: a public file or one shared through a project belongs to
    someone else's folder, and listing it here would let a rename or delete
    from a desktop reach it. With enforcement on, each is also checked for
    read like any GET.
    """
    subject = _permission_subject(dav_headers)
    enforced = _permission_checks_enabled() and _permission_enforcement_enabled()
    policy = None
    if enforced:
        try:
            policy = object_permission_store.load_policy(_data_dir())
        except (OSError, ValueError) as exc:
            # Never an empty folder: a sync client reads that as "every file
            # was deleted" and deletes its copies. It answered 207 with an
            # empty listing (and 404 for each file) while the policy was broken.
            raise object_webdav.DavRequestError(503, PERMISSION_POLICY_UNAVAILABLE_MESSAGE) from exc
    try:
        records = object_records.read_collection_records(USER_FILES_COLLECTION, base_dir=_data_dir())
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        records = []  # no file uploaded yet: a genuinely empty folder
    except (OSError, ValueError) as exc:
        raise object_webdav.DavRequestError(
            503, "Your files are temporarily unavailable. Try again shortly."
        ) from exc
    mine = []
    for record in records:
        if record.get("owner_id") != user_id:
            continue
        if enforced and not object_permissions.check_permission(
            subject, object_permissions.READ, policy=policy,
            collection=USER_FILES_COLLECTION, record=record,
        ).allowed:
            continue
        mine.append(record)

    folder: dict[str, object_webdav.DavFile] = {}
    for name, record in object_webdav.folder_names(mine).items():
        created = _webdav_timestamp(record.get("created_at"))
        try:
            stat = object_user_files.file_path(
                user_id, str(record.get("id") or ""), base_dir=_data_dir()
            ).stat()
            size, modified = stat.st_size, stat.st_mtime
        except (OSError, object_user_files.InvalidUserFileError):
            # the bytes are missing: still listed (the record exists), and
            # a GET says so with a 404 rather than the file vanishing
            try:
                size = int(record.get("size") or 0)
            except ValueError:
                size = 0
            modified = created or 0.0
        folder[name] = object_webdav.DavFile(
            name=name, record=record, size=size, modified=modified, created=created or modified
        )
    return folder


def _webdav_folder_modified(folder: dict[str, object_webdav.DavFile]) -> float:
    """When the folder last changed: the files collection's own file moves
    on every create, rename and delete, which the files' times alone miss."""
    records = Path(_data_dir()) / "collections" / USER_FILES_COLLECTION / "records.tsv"
    try:
        return records.stat().st_mtime
    except OSError:
        return max((f.modified for f in folder.values()), default=0.0)


async def _send_webdav_error(send, status: int, message: str, extra: list[tuple[str, str]] | None = None) -> None:
    await _send_response(
        send,
        status=status,
        headers=[("content-type", "text/plain; charset=utf-8")] + (extra or []),
        body=(message + "\n").encode("utf-8"),
    )


async def _handle_webdav(send, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
    """Serve /dav/: a person's files as a folder (WebDAV class 1)."""
    if not _webdav_enabled():
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"WebDAV is disabled. Set {WEBDAV_ENABLED_ENV}=true and {USER_FILES_ENABLED_ENV}=true.",
            },
            status=404,
        )
        return
    if method == "OPTIONS":
        await _send_response(
            send,
            status=200,
            headers=[("dav", "1"), ("allow", _WEBDAV_ALLOW), ("ms-author-via", "DAV"), ("content-length", "0")],
            body=b"",
        )
        return
    identity = _webdav_identity(headers)
    if identity is None:
        await _send_webdav_error(
            send, 401,
            "Sign in with any user name and one of your API keys (dbk_...) as the password.",
            [("www-authenticate", _WEBDAV_REALM)],
        )
        return
    dav_headers, user_id = identity
    if method in _WEBDAV_FOLDER_METHODS and not await _user_files_collection_allowed(
        send, dav_headers, object_permissions.READ, method=method
    ):
        # Refused, never an empty folder: a sync client deletes its copies
        # of files it is told are gone. 403 like the JSON list route.
        return
    try:
        kind, name = object_webdav.split_path(path)
        if method == "PROPFIND":
            await _webdav_propfind(send, dav_headers, user_id, kind, name, body)
        elif method in {"GET", "HEAD"}:
            await _webdav_get(send, dav_headers, user_id, kind, name, head=method == "HEAD")
        elif method == "PUT":
            await _webdav_put(send, dav_headers, user_id, kind, name, body)
        elif method == "DELETE":
            await _webdav_delete(send, dav_headers, user_id, kind, name)
        elif method in {"MOVE", "COPY"}:
            await _webdav_move_or_copy(send, dav_headers, user_id, kind, name, copy=method == "COPY")
        elif method == "PROPPATCH":
            await _webdav_proppatch(send, dav_headers, user_id, kind, name, body)
        elif method == "MKCOL":
            await _send_webdav_error(
                send, 405, "Folders are not supported here: your files are one list.",
                [("allow", _WEBDAV_ALLOW)],
            )
        else:
            # LOCK/UNLOCK included: see object_webdav on why there is no fake lock
            await _send_webdav_error(send, 405, f"{method} is not supported.", [("allow", _WEBDAV_ALLOW)])
    except object_webdav.DavRequestError as exc:
        await _send_webdav_error(send, exc.status, str(exc))


def _webdav_file(folder: dict[str, object_webdav.DavFile], name: str | None) -> object_webdav.DavFile:
    found = object_webdav.lookup(folder, name or "")
    if found is None:
        raise object_webdav.DavRequestError(404, "No such file.")
    return folder[found]


async def _webdav_propfind(send, dav_headers, user_id, kind, name, body) -> None:
    depth = object_webdav.parse_depth(dav_headers.get("depth"))
    wanted = object_webdav.parse_propfind(body)
    folder = _webdav_folder(dav_headers, user_id)
    folder_time = _webdav_folder_modified(folder)
    # the files quota, so a desktop shows real free space rather than its disk's
    used = object_user_files.usage_bytes(user_id, base_dir=_data_dir())
    quota = _env_int(USER_FILES_QUOTA_ENV, DEFAULT_USER_FILES_QUOTA)
    files_entry = (
        object_webdav.href(object_webdav.FILES_FOLDER, folder=True),
        object_webdav.folder_props(object_webdav.FILES_FOLDER, folder_time, used=used, available=quota - used),
    )
    file_entries = [
        (object_webdav.href(object_webdav.FILES_FOLDER, f.name), object_webdav.file_props(f))
        for f in folder.values()
    ]
    # The tree is two levels deep, so Depth: infinity is answered in full
    # rather than refused: it costs no more than Depth: 1 on the files folder.
    if kind == "root":
        responses = [(object_webdav.href(folder=True), object_webdav.folder_props("dav", folder_time))]
        if depth != "0":
            responses.append(files_entry)
        if depth == "infinity":
            responses.extend(file_entries)
    elif kind == "files":
        responses = [files_entry] + (file_entries if depth != "0" else [])
    else:
        f = _webdav_file(folder, name)
        responses = [(object_webdav.href(object_webdav.FILES_FOLDER, f.name), object_webdav.file_props(f))]
    await _send_response(
        send,
        status=207,
        headers=[("content-type", "application/xml; charset=utf-8")],
        body=object_webdav.multistatus(responses, wanted),
    )


async def _webdav_get(send, dav_headers, user_id, kind, name, *, head: bool) -> None:
    folder = _webdav_folder(dav_headers, user_id)
    if kind != "file":
        entries = (
            [(object_webdav.href(object_webdav.FILES_FOLDER, folder=True), object_webdav.FILES_FOLDER + "/")]
            if kind == "root"
            else [(object_webdav.href(object_webdav.FILES_FOLDER, n), n) for n in sorted(folder, key=str.lower)]
        )
        page = object_webdav.folder_html("Files" if kind == "files" else "dav", entries)
        await _send_response(
            send, status=200,
            headers=[("content-type", "text/html; charset=utf-8"), ("content-length", str(len(page)))],
            body=b"" if head else page,
        )
        return
    f = _webdav_file(folder, name)
    if not await _user_file_allowed(
        send, dav_headers, object_permissions.READ, record=f.record, method="GET", collection_checked=True
    ):
        return
    common = [
        ("etag", f.etag),
        ("last-modified", object_webdav.http_date(f.modified)),
        ("accept-ranges", "bytes"),
        ("x-content-type-options", "nosniff"),
        # served from the server's own origin: an uploaded page must not run
        ("content-security-policy", "sandbox"),
    ]
    if object_webdav.etag_matches(dav_headers.get("if-none-match"), f.etag):
        await _send_response(send, status=304, headers=common, body=b"")
        return
    try:
        content = object_user_files.read_file(user_id, f.record_id, base_dir=_data_dir())
    except (object_user_files.UserFileNotFoundError, object_user_files.InvalidUserFileError):
        raise object_webdav.DavRequestError(404, "File bytes missing.") from None
    content_type = f.content_type
    disposition = "inline" if content_type in _INLINE_CONTENT_TYPES else "attachment"
    headers = [("content-type", content_type), ("content-disposition", disposition)] + common
    try:
        wanted = object_webdav.parse_range(dav_headers.get("range"), len(content))
    except object_webdav.DavRequestError:
        await _send_response(
            send, status=416, headers=[("content-range", f"bytes */{len(content)}")], body=b""
        )
        return
    status = 200
    if wanted is not None:
        start, end = wanted
        content = content[start:end + 1]
        status = 206
        headers.append(("content-range", f"bytes {start}-{end}/{f.size}"))
    headers.append(("content-length", str(len(content))))
    await _send_response(send, status=status, headers=headers, body=b"" if head else content)


def _webdav_preconditions(dav_headers, existing: object_webdav.DavFile | None) -> None:
    """If-Match / If-None-Match against the file a write would touch: how a
    client that read a file makes sure it is not overwriting someone else's
    newer copy, and how "create, but only if new" is asked."""
    etag = existing.etag if existing else None
    if_match = dav_headers.get("if-match")
    if if_match and not object_webdav.etag_matches(if_match, etag):
        raise object_webdav.DavRequestError(412, "The file changed (If-Match).")
    if_none_match = dav_headers.get("if-none-match")
    if if_none_match and object_webdav.etag_matches(if_none_match, etag):
        raise object_webdav.DavRequestError(412, "The file exists (If-None-Match).")


def _webdav_content_type(name: str, sent: str | None) -> str:
    guessed = object_webdav.guess_type(name)
    sent = (sent or "").split(";")[0].strip().lower()
    if guessed == "application/octet-stream" and sent:
        return sent
    return guessed


async def _webdav_put(send, dav_headers, user_id, kind, name, body) -> None:
    if kind != "file":
        raise object_webdav.DavRequestError(405, "A folder cannot be written; PUT a file inside /dav/files/.")
    name = object_webdav.check_new_name(name or "")
    folder = _webdav_folder(dav_headers, user_id)
    found = object_webdav.lookup(folder, name)
    existing = folder[found] if found else None
    _webdav_preconditions(dav_headers, existing)
    content_type = _webdav_content_type(name, dav_headers.get("content-type"))
    if existing is None:
        stored = await _create_user_file(
            send, dav_headers, owner_id=user_id, filename=name, content=body, content_type=content_type
        )
        if stored is not None:
            await _send_response(send, status=201, headers=[("content-length", "0")], body=b"")
        return
    quota_error = _user_files_quota_error(user_id, len(body), freeing=existing.size)
    if quota_error is not None:
        raise object_webdav.DavRequestError(507, quota_error)
    # The file's If-Match was judged above against the row the gates judge;
    # the write refuses if the row under the lock is another (S52).
    updated = await _gated_update(
        dav_headers,
        collection=USER_FILES_COLLECTION,
        record_id=existing.record_id,
        existing=existing.record,
        changes={"size": str(len(body)), "content_type": content_type},
        now=datetime.now(timezone.utc),
        shape_answer=False,  # WebDAV answers with no body
    )
    if isinstance(updated, _WriteRefusal):
        await updated.replay(send)
        return
    object_user_files.save_file(user_id, existing.record_id, body, base_dir=_data_dir())
    await _send_response(send, status=204, headers=[], body=b"")


async def _webdav_delete(send, dav_headers, user_id, kind, name) -> None:
    if kind != "file":
        raise object_webdav.DavRequestError(403, "The folder itself cannot be deleted.")
    # decided before the lookup, as DELETE /api/files/{id} is
    if not await _user_files_collection_allowed(send, dav_headers, object_permissions.DELETE, method="DELETE"):
        return
    f = _webdav_file(_webdav_folder(dav_headers, user_id), name)
    _webdav_preconditions(dav_headers, f)
    if not await _user_file_allowed(
        send, dav_headers, object_permissions.DELETE, record=f.record, method="DELETE", collection_checked=True
    ):
        return
    if await _remove_user_file(send, dav_headers, f.record):
        await _send_response(send, status=204, headers=[], body=b"")


async def _webdav_move_or_copy(send, dav_headers, user_id, kind, name, *, copy: bool) -> None:
    if kind != "file":
        raise object_webdav.DavRequestError(403, "Folders cannot be moved or copied.")
    dest_kind, dest_name = object_webdav.split_path(
        object_webdav.destination_path(dav_headers.get("destination"))
    )
    if dest_kind != "file":
        raise object_webdav.DavRequestError(403, "Files can only move or copy within /dav/files/.")
    dest_name = object_webdav.check_new_name(dest_name or "")
    overwrite = object_webdav.parse_overwrite(dav_headers.get("overwrite"))
    # a rename is a record update: its U1 is decided before the lookup, as
    # the record route decides it (_gated_update is told: collection_asked)
    now = datetime.now(timezone.utc)
    if not copy and await _record_write_denied_before_lookup(
        send, dav_headers, object_permissions.UPDATE, collection=USER_FILES_COLLECTION, now=now
    ):
        return
    folder = _webdav_folder(dav_headers, user_id)
    source = _webdav_file(folder, name)
    found = object_webdav.lookup(folder, dest_name)
    target = folder[found] if found else None
    if target is not None and target.record_id == source.record_id:
        if copy or dest_name == source.name:
            raise object_webdav.DavRequestError(403, "Source and destination are the same file.")
        target = None  # a rename that only changes case
    if target is not None:
        if not overwrite:
            raise object_webdav.DavRequestError(412, "The destination exists (Overwrite: F).")
        if not await _user_file_allowed(send, dav_headers, object_permissions.DELETE, record=target.record, method="DELETE"):
            return
    content_type = _webdav_content_type(dest_name, source.content_type)

    if copy:
        if not await _user_file_allowed(
            send, dav_headers, object_permissions.READ, record=source.record, method="GET",
            collection_checked=True,
        ):
            return
        try:
            content = object_user_files.read_file(user_id, source.record_id, base_dir=_data_dir())
        except (object_user_files.UserFileNotFoundError, object_user_files.InvalidUserFileError):
            raise object_webdav.DavRequestError(404, "File bytes missing.") from None
        if target is not None and not await _remove_user_file(send, dav_headers, target.record):
            return
        stored = await _create_user_file(
            send, dav_headers, owner_id=user_id, filename=dest_name, content=content, content_type=content_type
        )
        if stored is not None:
            await _send_response(send, status=204 if target else 201, headers=[], body=b"")
        return

    # Kept difference: an overwriting rename removes the destination
    # before the rename's own gates run, so a rename they refuse has
    # already removed it. Reordering would change which refusal wins.
    if target is not None and not await _remove_user_file(send, dav_headers, target.record):
        return
    updated = await _gated_update(
        dav_headers,
        collection=USER_FILES_COLLECTION,
        record_id=source.record_id,
        existing=source.record,
        changes={"filename": dest_name, "content_type": content_type},
        now=now,
        collection_asked=True,
        shape_answer=False,  # WebDAV answers with no body
    )
    if isinstance(updated, _WriteRefusal):
        await updated.replay(send)
        return
    await _send_response(send, status=204 if target else 201, headers=[], body=b"")


async def _webdav_proppatch(send, dav_headers, user_id, kind, name, body) -> None:
    """No property here is writable (sizes and times are the file's own);
    each one a client tries to set is refused with 403, which clients that
    set times after an upload (Windows, Finder) accept and carry on."""
    names = object_webdav.parse_proppatch(body)
    if kind == "file":
        f = _webdav_file(_webdav_folder(dav_headers, user_id), name)
        target = object_webdav.href(object_webdav.FILES_FOLDER, f.name)
    else:
        target = object_webdav.href(*( [object_webdav.FILES_FOLDER] if kind == "files" else []), folder=True)
    await _send_response(
        send,
        status=207,
        headers=[("content-type", "application/xml; charset=utf-8")],
        body=object_webdav.proppatch_refused(target, names),
    )


async def _send_bytes(
    send,
    content: bytes,
    *,
    content_type: str,
    status: int = 200,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    response_headers = [
        (b"content-type", content_type.encode("latin-1", "replace")),
        (b"content-length", str(len(content)).encode("ascii")),
    ]
    response_headers.extend(extra_headers or [])
    await send(
        {"type": "http.response.start", "status": status, "headers": response_headers}
    )
    await send({"type": "http.response.body", "body": content})


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


AI_CHAT_ENABLED_ENV = "DBBASIC_ENABLE_AI_CHAT"
AI_CHAT_TIMEOUT_ENV = "DBBASIC_AI_TIMEOUT_SECONDS"
AI_DEFAULT_MODEL_ENV = "DBBASIC_AI_DEFAULT_MODEL"
AI_EFFORT_ENV = "DBBASIC_AI_EFFORT"
AI_BUILDER_EFFORT_ENV = "DBBASIC_AI_BUILDER_EFFORT"
AI_MAX_TOKENS_CAP_ENV = "DBBASIC_AI_MAX_TOKENS_CAP"
DEFAULT_AI_MODEL = "anthropic:claude-haiku-5-5"
DEFAULT_AI_TIMEOUT_SECONDS = 60.0
AI_PRICES_COLLECTION = "ai_prices"
AI_USAGE_COLLECTION = "ai_usage"


def _env_choice(name: str, choices: tuple[str, ...], default: str) -> str:
    raw = os.environ.get(name, "").strip().lower()
    return raw if raw in choices else default


def _text_field(value) -> str:
    return str(value if value is not None else "").strip()


def _utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _handle_ai_chat(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """One AI conversation turn using the caller's stored provider key.

    The model may call a caller-chosen subset of the MCP tool catalog;
    every tool call dispatches through the server's own routing with the
    caller's credentials, so the AI can do exactly what the caller could
    do directly — nothing more — and it all lands in the audit trail.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if not _env_enabled(AI_CHAT_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"AI chat is disabled. Set {AI_CHAT_ENABLED_ENV}=true."},
            status=403,
        )
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send,
            {"status": "error", "error": "AI chat requires a signed-in session."},
            status=401,
        )
        return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    message = payload.get("message")
    model = payload.get("model") or os.environ.get(AI_DEFAULT_MODEL_ENV, DEFAULT_AI_MODEL)
    tool_names = payload.get("tools") or []
    system = payload.get("system")
    # Per-request system text (the local time, the last page read). Kept
    # out of `system` so the stable instructions can be prompt-cached; see
    # object_ai's CACHE_CONTROL comment.
    context = payload.get("context")

    if not isinstance(tool_names, list) or not all(
        isinstance(name, str) and name for name in tool_names
    ):
        await _send_json(
            send,
            {"status": "error", "error": "tools must be a list of MCP tool names"},
            status=400,
        )
        return

    try:
        service, model_name = object_ai.split_model(model)
        provider_tools = object_ai.mcp_tools_as_provider_tools(
            tool_names, object_mcp.TOOLS, service=service
        )
        max_rounds_raw = payload.get("max_rounds", object_ai.DEFAULT_MAX_ROUNDS)
        if isinstance(max_rounds_raw, bool) or not isinstance(max_rounds_raw, int):
            raise object_ai.InvalidChatRequestError("max_rounds must be an integer")
        max_rounds = max_rounds_raw
        stream = payload.get("stream", False)
        if not isinstance(stream, bool):
            raise object_ai.InvalidChatRequestError("stream must be true or false")
        mode = object_ai.chat_mode(tool_names)
        max_tokens = object_ai.resolve_max_tokens(
            payload.get("max_tokens"), mode=mode, stream=stream,
            cap=_env_int(AI_MAX_TOKENS_CAP_ENV, 0) or None,
        )
        effort = object_ai.resolve_effort(
            payload.get("effort"), mode=mode,
            conversation_default=_env_choice(
                AI_EFFORT_ENV, object_ai.EFFORT_LEVELS, object_ai.DEFAULT_CONVERSATION_EFFORT),
            builder_default=_env_choice(
                AI_BUILDER_EFFORT_ENV, object_ai.EFFORT_LEVELS, object_ai.DEFAULT_BUILDER_EFFORT),
        )
    except (object_ai.InvalidChatRequestError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    # --- chat attachments: file ids -> provider-neutral parts ----------------
    #
    # Resolved HERE, after the key check and before any provider call, so a
    # refused attachment costs nothing. The split of labour: this handler
    # does all the I/O (ownership, record lookup, blob read) and
    # object_ai.attachment_part does the pure classification, so the gate
    # logic is testable without a data directory.
    #
    # OWNERSHIP IS STRICT in v1: the caller may attach only files whose
    # record they own. Deliberately not consulting record_shares yet -- a
    # share grants READ of the record, and whether that extends to feeding
    # the blob into an AI provider is a real question (the provider sees
    # the content), so it waits to be decided rather than being implied.
    # The refusal says so.
    #
    # Owning the file is not enough under enforcement: sending its bytes to
    # a provider is a read, so it also needs what GET /api/files/{id} needs
    # (_user_attachment_readable). Without that, a policy granting nothing
    # on files still let the owner fallback feed the file to the provider.
    #
    # Every problem is reported at once (the blockers idiom): a user who
    # attached four files does not want them peeled back one error at a
    # time.
    attachment_ids = payload.get("attachments") or []
    attachment_parts: list[dict[str, Any]] = []
    if attachment_ids:
        if not isinstance(attachment_ids, list) or not all(
            isinstance(fid, str) and fid for fid in attachment_ids
        ):
            await _send_json(
                send,
                {"status": "error", "error": "attachments must be a list of file ids"},
                status=400,
            )
            return
        problems: list[str] = []
        # asked before any file is looked up, as GET /api/files/{id} asks it
        files_readable = await _user_attachment_readable(headers, None)
        if files_readable is not True and files_readable is not False:
            # the policy could not be read (503): the server's problem, not
            # the attachments'
            await files_readable.replay(send)
            return
        if files_readable is False:
            # the same for every id, existing or not, so it says nothing
            # about which files exist
            problems.append(
                "Attachments are read as files, and the permission policy "
                "does not let you read files."
            )
        checked_ids = attachment_ids[: object_ai.MAX_ATTACHMENTS_PER_TURN + 1] if files_readable else []
        for fid in checked_ids:
            # Someone else's file answers exactly like a missing one: naming
            # it ("<filename>: not your file") let any signed-in user read
            # other people's filenames by guessing ids.
            not_found = (
                f"{fid}: no such file among yours. Chat "
                f"attachments are owner-only for now -- a share grants "
                f"read of the record, and whether that extends to sending "
                f"the content to an AI provider is deliberately not yet "
                f"decided."
            )
            try:
                record = object_records.get_collection_record(
                    USER_FILES_COLLECTION, fid, base_dir=_data_dir()
                )
            except Exception:
                problems.append(not_found)
                continue
            if str(record.get("owner_id") or "") != str(session.user_id):
                problems.append(not_found)
                continue
            readable = await _user_attachment_readable(headers, record)
            if readable is not True:
                if readable is not False:
                    await readable.replay(send)  # 503, as above
                    return
                problems.append(not_found)
                continue
            try:
                blob = object_user_files.read_file(
                    str(record.get("owner_id")), fid, base_dir=_data_dir()
                )
            except Exception:
                problems.append(f"{record.get('filename') or fid}: bytes are missing")
                continue
            try:
                attachment_parts.append(object_ai.attachment_part(
                    str(record.get("filename") or fid),
                    str(record.get("content_type") or ""),
                    blob,
                ))
            except object_ai.InvalidChatRequestError as exc:
                problems.append(str(exc))
        if len(attachment_ids) > object_ai.MAX_ATTACHMENTS_PER_TURN:
            problems.append(
                f"{len(attachment_ids)} attachments; the limit is "
                f"{object_ai.MAX_ATTACHMENTS_PER_TURN} per message."
            )
        if problems:
            await _send_json(
                send,
                {"status": "error",
                 "error": " ".join(problems), "problems": problems},
                status=400,
            )
            return

    key = object_service_keys.get_service_key(session.user_id, service, base_dir=_data_dir())
    if key is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": (
                    f"No {service} key stored. Set one with "
                    f"PUT /identity/users/{session.user_id}/service-keys."
                ),
            },
            status=400,
        )
        return

    authorization = headers.get("authorization") or f"Bearer {cookie_token}"
    allowed_tools = set(tool_names)
    loop = asyncio.get_running_loop()
    timeout = _env_float(AI_CHAT_TIMEOUT_ENV, DEFAULT_AI_TIMEOUT_SECONDS)

    def send_http(url: str, request_headers, request_body: bytes) -> tuple[int, bytes]:
        request = urllib.request.Request(
            url, data=request_body, method="POST", headers=dict(request_headers)
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in allowed_tools:
            return {"http_status": 400, "response": {"error": f"Tool not offered: {name}"}}
        try:
            tool_method, tool_path, tool_query, tool_body = object_mcp.tool_route(
                name, dict(arguments or {})
            )
        except ValueError as exc:
            return {"http_status": 400, "response": {"error": str(exc)}}
        future = asyncio.run_coroutine_threadsafe(
            _internal_request(
                tool_method, tool_path, tool_query, tool_body, authorization=authorization
            ),
            loop,
        )
        status, response_payload = future.result(timeout=timeout)
        return {"http_status": status, "response": response_payload}

    def send_http_stream(url: str, request_headers, request_body: bytes):
        request = urllib.request.Request(
            url, data=request_body, method="POST", headers=dict(request_headers)
        )
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc.code, [exc.read()]

        def lines():
            # Closed when the parser stops reading (message_stop) or fails;
            # urlopen's timeout bounds each read, so a stalled stream ends
            # in an OSError rather than a hung turn.
            with response:
                yield from response

        return response.status, lines()

    turn_started = time.monotonic()
    run_kwargs = dict(
        send_http=send_http,
        dispatch_tool=dispatch_tool,
        service=service,
        model=model_name,
        key=key,
        message=message,
        system=system if isinstance(system, str) else None,
        context=context if isinstance(context, str) else None,
        tools=provider_tools,
        history=payload.get("history"),
        attachments=attachment_parts or None,
        max_rounds=max_rounds,
        max_tokens=max_tokens,
        effort=effort,
    )

    def finish_turn(result: dict[str, Any]) -> dict[str, Any]:
        """Record the turn (cost, usage, history) and build the response.

        Shared by the JSON and the streamed response, so a streamed turn is
        priced and recorded by exactly the same code.
        """
        # Cost recording is server-authoritative: the client never sees this
        # write and cannot omit or falsify it. Prices live in the ai_prices
        # collection (editable live, never hardcoded) -- a missing price row
        # still records the turn's tokens, just with a null cost, so pricing
        # gaps never fail a chat that otherwise succeeded.
        usage = result.get("usage") or {}
        tokens_in = int(usage.get("input_tokens") or 0)
        tokens_out = int(usage.get("output_tokens") or 0)
        price_row = object_ai.select_price_row(
            _read_ai_prices_or_empty(), provider=service, model=model_name
        )
        cost_cents = object_ai.cost_cents_for_usage(usage, price_row)
        usage["cost_cents"] = cost_cents

        # The TURN record is server-authoritative for the same reason the cost
        # is: the client used to write its own history row after the reply,
        # fire-and-forget, which lost any turn whose page died first (a real
        # one vanished that way during live debugging -- billed in ai_usage,
        # absent from history) and stamped no timestamp at all. The server
        # writes it here, before the reply is even sent, so history survives
        # whatever the page does next. session_id is minted by the page and
        # merely recorded -- grouping is the client's claim, existence is the
        # server's fact. Best-effort by design: a history write must never
        # fail a chat that succeeded.
        turn_record = {
            "id": object_ids.new_uuid4(),
            "input": message[:8000],
            # run_chat's key is "reply" -- "text" was a straight typo, live
            # since this write was added, and every source-presence test
            # passed anyway because none of them checked the RECORDED VALUE,
            # only that the strings existed somewhere in the file. Every
            # turn recorded before this fix has output == "" regardless of
            # what the model actually said; the reply the USER saw was
            # correct the whole time (the HTTP response spreads **result
            # directly), so this was invisible everywhere except the log
            # meant to make turns inspectable -- exactly where a session
            # review found it.
            "output": _text_field(result.get("reply"))[:20000],
            "kind": "ai",
            "owner_id": session.user_id,
            "session_id": _text_field(payload.get("session_id"))[:64],
            "source": _text_field(payload.get("source"))[:16] or "api",
            "model": f"{service}:{model_name}",
            "duration_ms": str(int((time.monotonic() - turn_started) * 1000)),
            "tool_calls": json.dumps([c.get("name") for c in
                                      (result.get("tool_calls") or []) if c.get("name")]),
            "created_at": _utc_now_iso(),
        }
        try:
            # write-path: the server's own history of a chat turn it just answered
            object_records.create_collection_record(
                "shell_commands", turn_record, base_dir=_data_dir(), actor=session.user_id)
        except Exception:
            pass  # the reply matters more than the record of it

        usage_record = {
            "id": object_ids.new_uuid4(),
            "owner_id": session.user_id,
            "provider": service,
            "model": model_name,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            # Cached prompt tokens are reported beside tokens_in, not inside
            # it, and billed at their own rates -- recorded separately so a
            # cached turn's spend can be re-derived from the row alone.
            "tokens_cache_read": int(usage.get("cache_read_input_tokens") or 0),
            "tokens_cache_write": int(usage.get("cache_creation_input_tokens") or 0),
        }
        if cost_cents is not None:
            usage_record["cost_cents"] = cost_cents
        try:
            # write-path: the server's own spend bookkeeping for a provider call
            object_records.create_collection_record(
                AI_USAGE_COLLECTION,
                usage_record,
                base_dir=_data_dir(),
                roots=get_object_roots(),
                actor=session.user_id,
            )
        except Exception as exc:
            # Recording usage is bookkeeping: the provider call already
            # happened and the user is owed the reply. Say so loudly in the
            # log (a missing row is lost spend data) but never fail the chat.
            _LOG.warning(
                "ai_usage row not recorded for user %s (%s:%s): %s: %s",
                session.user_id, service, model_name, type(exc).__name__, exc,
            )

        return {"status": "ok", "model": model, **result}

    if stream:
        await _stream_ai_chat(send, run_kwargs, send_http_stream, finish_turn,
                              loop=loop, timeout=timeout)
        return

    try:
        result = await asyncio.to_thread(object_ai.run_chat, **run_kwargs)
    except object_ai.InvalidChatRequestError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_ai.AIProviderError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=502)
        return
    except (TimeoutError, OSError) as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"AI provider request failed: {exc}"},
            status=502,
        )
        return

    await _send_json(send, finish_turn(result))


def _sse_event(kind: str, data: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n".encode("utf-8")


async def _stream_ai_chat(send, run_kwargs, send_http_stream, finish_turn, *,
                          loop, timeout: float) -> None:
    """The streamed form of one chat turn, as server-sent events.

    Events: ``text`` ({"text": delta}) while the model writes,
    ``tool_call`` (the tool log entry) after each tool runs, then exactly
    one of ``done`` (the same JSON the non-streamed endpoint returns,
    written after the turn is recorded) or ``error`` ({"status": "error",
    "error", "http_status"} -- the status the JSON endpoint would have
    used). Every check that can refuse a turn (flag, session, origin,
    body, model, tools, attachments, key) has already run, so those
    refusals stay ordinary JSON responses with their real status codes.

    The turn runs in a worker thread exactly like the JSON path; text and
    tool events hop back to the event loop to be written. A browser that
    goes away mid-turn does not stop it: the provider has been paid
    either way, so the turn finishes, runs its tools as the JSON path
    would, and is recorded -- only the writes to the closed connection
    are dropped.
    """
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-cache"),
            # Proxies (nginx) buffer responses by default, which would hold
            # every delta until the turn ends.
            (b"x-accel-buffering", b"no"),
        ],
    })
    client_gone = False

    async def write(kind: str, data: Any) -> None:
        nonlocal client_gone
        if client_gone:
            return
        try:
            await send({"type": "http.response.body", "body": _sse_event(kind, data),
                        "more_body": True})
        except Exception:  # noqa: BLE001 -- a closed connection must not fail the turn
            client_gone = True

    def on_event(kind: str, data: dict[str, Any]) -> None:
        future = asyncio.run_coroutine_threadsafe(write(kind, data), loop)
        try:
            future.result(timeout=timeout)
        except Exception:  # noqa: BLE001 -- see write()
            pass

    error: tuple[int, str] | None = None
    try:
        result = await asyncio.to_thread(
            object_ai.run_chat, **run_kwargs, stream=True,
            send_http_stream=send_http_stream, on_event=on_event)
    except object_ai.InvalidChatRequestError as exc:
        error = (400, str(exc))
    except object_ai.AIProviderError as exc:
        error = (502, str(exc))
    except (TimeoutError, OSError) as exc:
        error = (502, f"AI provider request failed: {exc}")

    if error is None:
        try:
            done = finish_turn(result)
        except Exception as exc:  # noqa: BLE001 -- the JSON path would 500 here
            error = (500, f"The turn ran but could not be recorded: {exc}")
        else:
            await write("done", done)
    if error is not None:
        await write("error", {"status": "error", "error": error[1], "http_status": error[0]})
    if not client_gone:
        try:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except Exception:  # noqa: BLE001
            pass


def _read_ai_prices_or_empty() -> list[dict[str, str]]:
    try:
        return object_records.read_collection_records(
            AI_PRICES_COLLECTION, base_dir=_data_dir(), roots=get_object_roots()
        )
    except (
        object_collections.CollectionNotFoundError,
        object_collections.InvalidCollectionNameError,
        OSError,
        ValueError,
    ):
        return []


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


TTS_ENABLED_ENV = "DBBASIC_ENABLE_TTS"
TTS_MAX_CHARS = 800
TTS_CLOUD_TIMEOUT_ENV = "DBBASIC_TTS_CLOUD_TIMEOUT_SECONDS"
DEFAULT_TTS_CLOUD_TIMEOUT_SECONDS = 30.0
TTS_ENGINES = ("local", "openai")


async def _handle_tts(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Speak one line of text through whatever engine is installed.

    Mirrors _handle_ai_chat's gating exactly: a feature flag first (off by
    default), then a signed-in session (app() has already refused a
    cross-origin cookie request, as for every route). Successful audio is cached
    to disk (object_tts.cache_path) so a repeated line costs one
    synthesis, not one per request.

    Two engines, chosen per request via the "engine" field ("local", the
    default, or "openai"): local shells out to whatever's on the box
    (espeak-ng in production, robotic but free and always available);
    openai calls the caller's own stored key against a real cloud TTS
    model for a real per-call cost. Neither silently falls back to the
    other -- a caller who asked for cloud quality and hits a provider
    error should see that error, not a surprise robot voice.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if not _env_enabled(TTS_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"TTS is disabled. Set {TTS_ENABLED_ENV}=true."},
            status=403,
        )
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send, {"status": "error", "error": "TTS requires a signed-in session."}, status=401
        )
        return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        await _send_json(send, {"status": "error", "error": "text is required"}, status=400)
        return
    if len(text) > TTS_MAX_CHARS:
        await _send_json(
            send,
            {"status": "error", "error": f"text exceeds {TTS_MAX_CHARS} characters"},
            status=413,
        )
        return

    voice = payload.get("voice")
    if voice is not None and not isinstance(voice, str):
        await _send_json(send, {"status": "error", "error": "voice must be a string"}, status=400)
        return

    engine = payload.get("engine") or "local"
    if engine not in TTS_ENGINES:
        await _send_json(
            send,
            {"status": "error", "error": f"engine must be one of {TTS_ENGINES}"},
            status=400,
        )
        return

    if engine == "openai":
        key = object_service_keys.get_service_key(session.user_id, "openai", base_dir=_data_dir())
        if key is None:
            await _send_json(
                send,
                {
                    "status": "error",
                    "error": (
                        "No openai key stored. Set one with "
                        f"PUT /identity/users/{session.user_id}/service-keys."
                    ),
                },
                status=400,
            )
            return

        timeout = _env_float(TTS_CLOUD_TIMEOUT_ENV, DEFAULT_TTS_CLOUD_TIMEOUT_SECONDS)

        def send_http(url: str, request_headers, request_body: bytes) -> tuple[int, bytes]:
            request = urllib.request.Request(
                url, data=request_body, method="POST", headers=dict(request_headers)
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        try:
            audio, content_type, _from_cache = await asyncio.to_thread(
                object_tts.synthesize_cloud, text, voice, key,
                send_http=send_http, base_dir=_data_dir(),
            )
        except object_tts.TTSProviderError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=502)
            return

        await _send_bytes(send, audio, content_type=content_type)
        return

    try:
        audio, _from_cache = await asyncio.to_thread(
            object_tts.synthesize, text, voice, base_dir=_data_dir()
        )
    except object_tts.TTSEngineNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=503)
        return
    except object_tts.TTSNotSupportedError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=501)
        return
    except object_tts.TTSSynthesisError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=502)
        return

    await _send_bytes(send, audio, content_type="audio/wav")


STT_ENABLED_ENV = "DBBASIC_ENABLE_STT"
STT_MAX_BYTES = 10_000_000
STT_TIMEOUT_ENV = "DBBASIC_STT_TIMEOUT_SECONDS"
DEFAULT_STT_TIMEOUT_SECONDS = 30.0
DEFAULT_STT_CONTENT_TYPE = "audio/webm"


async def _handle_stt(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Transcribe one recorded audio clip through OpenAI's cloud STT.

    Mirrors _handle_tts's gating exactly (feature flag, then session; app()
    refuses a cross-origin cookie request first). There is no local-engine path here to fall
    back to -- see object_stt.py's docstring for why: voice input in this
    codebase is otherwise 100% browser-native SpeechRecognition, which
    never reaches the server at all. This is the "not on device"
    alternative, for browsers/devices that lack that API entirely.

    The request body is the raw audio bytes themselves (whatever
    MediaRecorder produced client-side), not JSON -- the client's own
    Content-Type header says what format it is.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if not _env_enabled(STT_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"STT is disabled. Set {STT_ENABLED_ENV}=true."},
            status=403,
        )
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send, {"status": "error", "error": "STT requires a signed-in session."}, status=401
        )
        return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    if not body:
        await _send_json(send, {"status": "error", "error": "audio body is required"}, status=400)
        return
    if len(body) > STT_MAX_BYTES:
        await _send_json(
            send,
            {"status": "error", "error": f"audio exceeds {STT_MAX_BYTES} bytes"},
            status=413,
        )
        return

    key = object_service_keys.get_service_key(session.user_id, "openai", base_dir=_data_dir())
    if key is None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": (
                    "No openai key stored. Set one with "
                    f"PUT /identity/users/{session.user_id}/service-keys."
                ),
            },
            status=400,
        )
        return

    content_type = (headers.get("content-type") or DEFAULT_STT_CONTENT_TYPE).strip()
    timeout = _env_float(STT_TIMEOUT_ENV, DEFAULT_STT_TIMEOUT_SECONDS)

    def send_http(url: str, request_headers, request_body: bytes) -> tuple[int, bytes]:
        request = urllib.request.Request(
            url, data=request_body, method="POST", headers=dict(request_headers)
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        text = await asyncio.to_thread(
            object_stt.transcribe_cloud, body, content_type, key, send_http=send_http,
        )
    except object_stt.STTProviderError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=502)
        return

    await _send_json(send, {"status": "ok", "text": text})


READER_ENABLED_ENV = "DBBASIC_ENABLE_READER"
READER_TIMEOUT_SECONDS_ENV = "DBBASIC_READER_TIMEOUT_SECONDS"
READER_MAX_BYTES_ENV = "DBBASIC_READER_MAX_BYTES"
DEFAULT_READER_TIMEOUT_SECONDS = 10.0
DEFAULT_READER_MAX_BYTES = 2_000_000


async def _handle_read(
    send,
    method: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """Fetch one URL server-side and return {title, text, links}.

    Mirrors _handle_tts's gating shape exactly: a feature flag first (off
    by default), then a signed-in session (app() has already refused a
    cross-origin cookie request, as for every route) -- the capability
    being gated is the server reaching outbound, not the fetched content
    (which is public web data either way). The global per-request rate
    limiter above already covers this path like every other route; the
    SSRF gate itself lives in object_reader and cannot be bypassed here.
    """
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if not _env_enabled(READER_ENABLED_ENV):
        await _send_json(
            send,
            {"status": "error", "error": f"Reader is disabled. Set {READER_ENABLED_ENV}=true."},
            status=403,
        )
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send, {"status": "error", "error": "Reader requires a signed-in session."}, status=401
        )
        return

    # A cross-origin request that carries only the session cookie never gets
    # here: app() refuses it for every route (403 "Cross-origin cookie
    # request rejected") before any handler runs.

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    url = payload.get("url")
    if not isinstance(url, str) or not url.strip():
        await _send_json(send, {"status": "error", "error": "url is required"}, status=400)
        return

    timeout = _env_float(READER_TIMEOUT_SECONDS_ENV, DEFAULT_READER_TIMEOUT_SECONDS)
    max_bytes = _env_int(READER_MAX_BYTES_ENV, DEFAULT_READER_MAX_BYTES)

    try:
        result = await asyncio.to_thread(
            object_reader.read_page, url.strip(), timeout=timeout, max_bytes=max_bytes
        )
    except object_reader.ReaderError as exc:
        try:
            object_logs.append_object_log(
                "object_reader", "WARNING", f"read_page refused/failed: {exc}", base_dir=_data_dir()
            )
        except Exception:
            pass
        await _send_json(send, {"status": "error", "error": str(exc)}, status=502)
        return

    try:
        object_logs.append_object_log(
            "object_reader",
            "INFO",
            f"read_page fetched {url.strip()} -> {result['final_url']} "
            f"truncated={result['truncated']} actor={session.user_id}",
            base_dir=_data_dir(),
        )
    except Exception:
        pass

    await _send_json(send, {"status": "ok", **result})


async def _handle_search(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    search_query = (query.get("q") or "").strip()
    if not search_query:
        await _send_json(
            send,
            {"status": "error", "error": "Search requires a q query parameter."},
            status=400,
        )
        return

    try:
        limit = _query_int(
            query,
            "limit",
            default=object_search.DEFAULT_COLLECTION_LIMIT,
            minimum=1,
            maximum=object_search.MAX_COLLECTION_LIMIT,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    requested_raw = (query.get("collections") or "").strip()
    requested = {name.strip() for name in requested_raw.split(",") if name.strip()} or None

    subject = None
    policy = None
    enforced = _permission_enforcement_enabled()
    # Not enforced (off or audit): the off-mode admin gate decides. In audit
    # mode a refused request is still decided per collection and logged below.
    gate_error = None
    if not enforced:
        gate_error = _admin_token_gate_error(headers, f"Search requires {ADMIN_TOKEN_ENV}.")
    if _permission_checks_enabled():
        subject = _permission_subject(headers)
        policy, policy_error = _load_policy_for_request(headers)
        if policy is None:
            if enforced:
                await _send_policy_unavailable(send, headers, policy_error or "")
                return
            subject = None  # audit only, nothing to decide against
    if gate_error is not None and subject is None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    results: dict[str, list[dict[str, str]]] = {}
    warnings: list[str] = []
    total = 0
    now = datetime.now(timezone.utc)  # one instant for every decision below
    try:
        # Lists every collection name, policy rules included, and so raises
        # while the policy file is broken (object_collections keeps a name
        # from quietly becoming known or unknown then). Reached only by the
        # admin token in that state; it gets the 503 with the detail.
        schema_summaries = object_schemas.list_schemas(base_dir=_data_dir())
    except (OSError, ValueError) as exc:
        await _send_policy_unavailable(send, headers, _policy_unavailable_error(exc))
        return
    for summary in schema_summaries:
        name = summary["name"]
        if requested is not None and name not in requested:
            continue
        try:
            schema = object_schemas.get_schema(name, base_dir=_data_dir())
        except (LookupError, ValueError):
            continue

        try:
            config = object_search.search_config(schema)
        except object_search.InvalidSearchConfigError as exc:
            warnings.append(f"{name}: {exc}")
            continue
        if config is None:
            continue

        if subject is not None and policy is not None:
            decision = object_permissions.check_permission(
                subject,
                object_permissions.READ,
                policy=policy,
                collection=name,
                now=now,
            )
            _append_permission_audit_entry(
                action=object_permissions.READ,
                object_id=None,
                collection=name,
                method="GET",
                subject=subject,
                enforced=enforced,
                decision=decision,
            )
            if enforced and not decision.allowed:
                continue
        if gate_error is not None:
            continue  # audit mode, refused by the admin gate: logged, nothing read

        row_filtered = subject is not None and policy is not None and enforced
        row_read = None
        try:
            if row_filtered:
                row_read = _read_records_for_row_filter(name, subject=subject, policy=policy, now=now)
                records = row_read.records
            else:
                records = object_records.read_collection_records(name, base_dir=_data_dir())
        except (
            object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError,
        ):
            records = []
            row_read = None
        except ValueError:
            continue

        if row_filtered and row_read is not None:
            records = _filter_records_for_row_read(
                row_read,
                collection=name,
                subject=subject,
                policy=policy,
            )

        matches = object_search.search_records(records, search_query, config, limit=limit)
        results[name] = matches
        total += len(matches)

    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    payload: dict[str, Any] = {
        "status": "ok",
        "query": search_query,
        "limit": limit,
        "results": results,
        "total_count": total,
    }
    if warnings:
        payload["warnings"] = warnings
    await _send_json(send, payload)


def _admin_token_gate_error_with_reason(
    headers: dict[str, str],
    missing_token_message: str,
    what: str,
) -> tuple[int, str] | None:
    """The admin gate, with a reason in the 401 for a signed-in non-operator.

    Same check and same status as `_admin_token_gate_error`; only the text
    changes, and only when the caller is signed in (an owner who would
    otherwise read a bare "Unauthorized" as "sign in"). Nothing is loosened.
    """
    gate_error = _admin_token_gate_error(headers, missing_token_message)
    if gate_error is None or gate_error[0] != 401:
        return gate_error
    if _permission_subject(headers).user_id is None:
        return gate_error
    return (401, f"Unauthorized: {what} need the operator (admin) token "
                 f"({ADMIN_TOKEN_ENV}); a signed-in user session is not enough.")


def _operator_only_gate_error(
    headers: dict[str, str],
    missing_token_message: str,
    route: str,
) -> tuple[int, str] | None:
    """The admin gate, answering a signed-in non-operator 403 rather than 401.

    `_admin_token_gate_error` says 401 "Unauthorized" to every caller that
    is not the operator, and to a user who IS signed in that reads as "sign
    in" (snoop F4). They are signed in; the route is simply not theirs. No
    credential, or one nobody could verify (an anonymous subject), keeps
    the 401.
    """
    gate_error = _admin_token_gate_error(headers, missing_token_message)
    if gate_error is None or gate_error[0] != 401:
        return gate_error
    if _permission_subject(headers).user_id is None:
        return gate_error
    return (403, f"{route} is operator-only: it needs {ADMIN_TOKEN_ENV} or an admin session.")


async def _handle_collections(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _operator_only_gate_error(
        headers,
        f"Collection listing requires {ADMIN_TOKEN_ENV}.",
        "Collection listing",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        collections = object_collections.list_collections(base_dir=_data_dir())
        user_objects = object_collections.list_user_object_groups(base_dir=_data_dir())
    except (OSError, ValueError) as exc:
        await _send_collection_names_error(send, headers, exc)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "collections": collections,
            "count": len(collections),
            # User objects (u_<id>_<name>) belong to no collection; they are
            # summarised per owner here instead.
            "user_objects": user_objects,
        },
    )


async def _send_collection_names_error(send, headers: dict[str, str], exc: BaseException) -> None:
    """Which names are collections depends on the permission policy's rules.

    While the policy cannot be read the answer is a 503 permission_policy_unavailable
    (with error_detail for the admin token), never a guess that would make a
    collection quietly known or unknown. Any other failure stays a 500.
    """
    error = _policy_read_error()
    if error is not None:
        await _send_policy_unavailable(send, headers, error)
        return
    await _send_json(send, {"status": "error", "error": str(exc)}, status=500)


async def _send_if_collection_missing(send, collection: str, headers: dict[str, str]) -> bool:
    """True when the collection does not exist or cannot be checked; the answer is sent."""
    try:
        object_collections.get_collection(collection, base_dir=_data_dir())
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
    except (OSError, ValueError) as exc:
        await _send_collection_names_error(send, headers, exc)
    else:
        return False
    return True


async def _handle_collection_get(
    send,
    method: str,
    collection: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _operator_only_gate_error(
        headers,
        f"Collection detail requires {ADMIN_TOKEN_ENV}.",
        "Collection detail",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        summary = object_collections.get_collection(collection, base_dir=_data_dir())
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except (OSError, ValueError) as exc:
        await _send_collection_names_error(send, headers, exc)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "collection": summary,
        },
    )


async def _handle_collection_records(
    send,
    method: str,
    collection: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "GET":
        await _handle_collection_records_get(send, collection, query, headers)
        return

    if method == "POST":
        await _handle_collection_record_create(send, collection, body, headers)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_collection_records_get(
    send,
    collection: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    # One reading of the clock for every decision this request makes: the
    # collection gate, the row filter, the field filter and the redaction.
    # Read per decision, a rule whose window closed mid-request let a row
    # through under the rule and then redacted it under no rule (nothing).
    now = datetime.now(timezone.utc)
    permission_check = None
    if _permission_checks_enabled():
        permission_check = await _collection_permission_check(
            send,
            headers,
            object_permissions.READ,
            collection=collection,
            method="GET",
            now=now,
        )
        if permission_check is None:
            return
    enforced = permission_check is not None and permission_check["enforced"]
    if not enforced and await _send_unenforced_gate_error(
        send, headers, f"Collection records require {ADMIN_TOKEN_ENV}."
    ):
        return

    row_read = None
    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        if enforced:
            # Every row, unless DBBASIC_ROW_FILTER_INDEX narrows the read to
            # the rows the subject could be allowed -- the row filter below
            # then runs on those. Same errors at the same point either way.
            row_read = _read_records_for_row_filter(
                collection,
                subject=permission_check["subject"],
                policy=permission_check["policy"],
                now=now,
            )
            records = row_read.records
        else:
            records = object_records.read_collection_records(collection, base_dir=_data_dir())
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    # 58's field filter (plan/vocabulary/58-query-filter-spec.md). Parsed
    # here, against the schema now known-valid (the read above already
    # confirmed the collection exists), but APPLIED below only after the
    # permission row filter has already run -- see the ordering note there.
    normalized_where: dict[str, list[dict[str, Any]]] = {}
    if _filtering_enabled():
        is_filterable = (
            _filterable_field_predicate(
                collection,
                subject=permission_check["subject"],
                policy=permission_check["policy"],
                decision=permission_check["decision"],
            )
            if enforced
            else _always_filterable
        )
        try:
            normalized_where = _parse_collection_record_filters(
                query,
                collection=collection,
                is_filterable=is_filterable,
            )
        except FilterParamError as exc:
            await _send_json(
                send,
                {
                    "status": "error",
                    "error": str(exc),
                    "code": "invalid_filter",
                    "param": exc.param,
                },
                status=400,
            )
            return
    elif any(key not in FILTER_RESERVED_PARAMS for key in query):
        _note_filtering_disabled_once()

    if enforced:
        try:
            # The permission row filter: applied first, unconditionally,
            # over every record read above. redact=False: field redaction
            # is deferred past the field filter below, so a filter on a
            # field an admin may filter but not see (schema-hidden) can
            # still match against its real value -- see
            # _filter_records_for_permission's docstring.
            records = _filter_records_for_row_read(
                row_read,
                collection=collection,
                subject=permission_check["subject"],
                policy=permission_check["policy"],
                redact=False,
            )
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return

    if normalized_where:
        if enforced:
            # Which fields may be filtered on was decided above for the
            # collection as a whole; what a caller may see is decided per
            # row. A row whose filtered field this caller cannot read on
            # THAT row never matches, so the filter cannot tell them the
            # value the row's redaction hides.
            records = _rows_with_readable_fields(
                records,
                normalized_where.keys(),
                collection=collection,
                subject=permission_check["subject"],
                policy=permission_check["policy"],
                now=now,
            )
        # The field filter: an ADDITIONAL AND over the row filter's own
        # output only (never the original `records`), which is what
        # structurally guarantees it can narrow the readable set but
        # never widen it -- see object_records.filter_records.
        records = object_records.filter_records(records, normalized_where)

    # 63: a `_rev` per row, computed HERE -- after the row filter (so it
    # only covers rows the caller may see) and BEFORE field redaction (so
    # it is taken over the full surfaced record the write-side precondition
    # will compare against). Getting that order wrong is the whole subtlety:
    # a rev computed over a trimmed row can never match update's, and every
    # If-Match built from a list would 409 forever.
    #
    # WHY THIS EXISTS. Without it a claiming agent had to GET each candidate
    # individually just to obtain a rev before it could claim safely -- an
    # extra round trip per attempt on the one path 63 was written for
    # ("claim becomes race-safe"). A list that hands back rows you cannot
    # act on without re-reading them is a list that made the caller do the
    # work twice.
    #
    # Only the WINDOW is hashed, never the whole filtered set: the cost is
    # one HMAC per returned row (<=1000, default 100), not per matching
    # row, so a narrow page over a large collection stays cheap.
    revs = None
    if _concurrency_enabled():
        rev_dir = _data_dir()
        revs = {
            # Keyed, as the single-record read's: see client_record_rev.
            str(record["id"]): object_records.client_record_rev(collection, record, base_dir=rev_dir)
            for record in records[offset:offset + limit]
            if record.get("id")
        }

    if enforced:
        try:
            records = _redact_records_for_permission(
                records,
                collection=collection,
                subject=permission_check["subject"],
                policy=permission_check["policy"],
                now=now,
            )
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return

    records_payload = object_records.collection_records_payload(
        collection,
        records,
        limit=limit,
        offset=offset,
    )
    # A parallel MAP rather than a `_rev` on each row, because the record
    # shape is a contract: the single-record read documents `_rev` as
    # "sibling metadata, never merged into record fields (must never
    # collide with a schema field or appear on write-back)". Merging it
    # into rows here would break that rule in the one place records are
    # most likely to be echoed straight back into a write.
    if revs is not None:
        records_payload["revs"] = revs
    await _send_json(send, {"status": "ok", **records_payload})


async def _handle_collection_changes(
    send,
    method: str,
    collection: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Collection change history requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_if_collection_missing(send, collection, headers):
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        changes = object_record_changes.list_record_changes(
            collection,
            base_dir=_data_dir(),
            limit=limit,
            offset=offset,
        )
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", **changes})


async def _handle_collection_record_changes(
    send,
    method: str,
    collection: str,
    record_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Collection record change history requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if await _send_if_collection_missing(send, collection, headers):
        return

    try:
        limit = _query_int(query, "limit", default=100, minimum=1, maximum=1000)
        offset = _query_int(query, "offset", default=0, minimum=0)
        changes = object_record_changes.list_record_changes(
            collection,
            record_id=record_id,
            base_dir=_data_dir(),
            limit=limit,
            offset=offset,
        )
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_records.InvalidRecordIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", **changes})


def _collection_has_owner_field(collection: str) -> bool:
    """True if the collection's schema declares an owner_id field.

    Used to decide whether a create should be stamped with the session's
    user as the owner. Schemaless or unknown collections return False (no
    field to stamp).
    """
    try:
        schema = object_schemas.get_schema(collection, base_dir=_data_dir())
    except Exception:
        return False
    return any(f.get("name") == "owner_id" for f in (schema.get("fields") or []))


_HOOK_METHOD = "BEFORE_WRITE"


def _before_write_hook_id(collection: str) -> str | None:
    """The collection's declared pre-write hook object id, if any.

    Declared as `hooks: {"before_write": "<object_id>"}` at the schema root
    (whitelisted in object_schemas normalization; deliberately NOT exposed via
    /api/schema -- a server-side concern, never a client hint). Absent or
    blank -> no hook, and the write path pays one cached-schema dict lookup.
    """
    try:
        schema = object_schemas.get_schema(collection, base_dir=_data_dir())
    except (LookupError, OSError, ValueError):
        return None
    hooks = schema.get("hooks")
    if isinstance(hooks, dict):
        hook_id = hooks.get("before_write")
        if isinstance(hook_id, str) and hook_id.strip():
            return hook_id.strip()
    return None


def _hook_protected_fields(collection: str) -> set[str]:
    """Fields a hook transform may never change: identity/ownership plus every
    read-only/computed field. The hook has rejection power and transform power
    over ordinary fields only -- it cannot reassign a record or forge
    server-owned values."""
    protected = {"id", "owner_id"}
    try:
        schema = object_schemas.get_schema(collection, base_dir=_data_dir())
    except (LookupError, OSError, ValueError):
        return protected
    for field in schema.get("fields", []):
        if not isinstance(field, dict):
            continue
        field_type = str(field.get("type") or "").lower()
        if (
            field.get("read_only")
            or field.get("readonly")
            or field.get("computed")
            or field_type == "computed"
        ):
            name = field.get("name")
            if name:
                protected.add(str(name))
    return protected


def _owner_value(value: Any) -> str:
    return "" if value is None else str(value).strip()


async def _refuse_owner_change(
    send,
    headers: dict[str, str],
    *,
    collection: str,
    existing: dict[str, Any],
    changes: dict[str, Any],
    candidate: dict[str, Any],
    permission_check: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    """Refuse an update that moves a record to another owner, unless the
    caller could have created it with that owner. True when a refusal has
    been sent.

    The create path refuses an owner_id naming somebody else unless an
    admin role or an `on_behalf` grant allows it (docs/permissions-model.md,
    "Who owns a record you create"). Update asked nothing of the kind: a
    role with an unconditional update grant (a billing manager on invoices,
    a manager on expenses or time logs, an assignee on a task) could PUT
    `owner_id` and hand the row to any user, who then read and edited it
    through the owner rules -- a client's bill given to a stranger. An
    owner's own row-filtered grant was never the hole: the rule is judged
    on the record as it would be, so it already refuses giving a row away.

    Changing owner_id (or user_id or created_by: see below) now needs
    exactly what creating the row with the new
    owner_id needs, asked of the record as it would be: an admin role, or
    an allow with `on_behalf: true` covering create on this collection whose
    row filter matches. Taking a row for yourself is a change of owner too
    (the old owner loses it), so it is asked the same way. An owner_id sent
    unchanged is no change: an honest client PUTs the whole record back.
    Only under enforcement, and never for the admin token (an operator, as
    on create); in-process writers (actions, the daemon) do not come here.
    Asked whether or not the schema declares owner_id: the owner rules read
    the stored value either way.
    """
    if not permission_check.get("enforced"):
        return False
    # Every owner key, not only owner_id (DRON A6 review, MED-1): the owner
    # rules, the owner fallback and an `owner` transition guard all read
    # owner_id, user_id AND created_by (object_permissions.OWNER_KEYS), so
    # a caller with update who set user_id or created_by to themselves in
    # one PUT was the row's owner in the next -- past an `owner` guard and
    # every `owner` rule. Undeclared keys of those names count too: a
    # schema that allows additional fields stores them, and the engine
    # reads the stored value whatever the schema declares.
    changed = [key for key in object_permissions.OWNER_KEYS
               if key in changes and _owner_value(changes.get(key)) != _owner_value(existing.get(key))]
    if not changed:
        return False
    key = changed[0]
    if _request_is_operator(headers):
        return False
    try:
        decision = object_permissions.check_create_on_behalf(
            permission_check["subject"],
            policy=permission_check["policy"],
            collection=collection,
            record=candidate,
            now=now,
        )
    except ValueError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Permission policy is invalid: {exc}"},
            status=500,
        )
        return True
    if decision.allowed:
        return False
    await _send_json(
        send,
        {
            "status": "error",
            "error": (
                f"{key} would move this record to another owner. Only an admin, or a "
                "role granted create with \"on_behalf\": true on this collection, may "
                "change who owns a record (owner_id, user_id and created_by all name "
                "an owner). Nothing was written."
            ),
            "code": "forbidden",
            "field": key,
        },
        status=403,
    )
    return True


# The object ids a site routing record makes reachable by URL, per collection
# (object_site_routes): a route's target, and a host's home and 404 objects.
_SITE_TARGET_FIELDS = {
    object_site_routes.SITE_ROUTES_COLLECTION: ("object_id",),
    object_site_routes.SITE_HOSTS_COLLECTION: ("home_object", "not_found_object"),
}


def _site_prefix_reaches_foreign_namespace(prefix: str, headers: dict[str, str]) -> bool:
    """True when a site_hosts `prefix` puts somebody else's user objects on
    URLs: convention routing maps `/<rest>` to `<prefix>_<rest>`, so prefix
    `u_1` serves `u_1_*` and prefix `u` serves every user's namespace."""
    if prefix == "u":
        return True
    parsed = parse_user_object_id(f"{prefix}_x")
    return parsed is not None and _numeric_caller_user_id(headers) != str(parsed[0])


async def _refuse_unrunnable_site_target(
    send,
    headers: dict[str, str],
    *,
    collection: str,
    record: Mapping[str, Any],
    permission_check: dict[str, Any],
) -> bool:
    """Refuse a site_routes / site_hosts row pointing at an object its writer
    could not run through /objects/{id}. True when a refusal has been sent.

    A route only maps a URL; the request through it is judged again when it
    runs (`_execute_object_method`). This refuses the write as well, so a
    signed-in user given create on site_routes cannot publish a URL onto
    another user's object at all (snoop F1: `/rey-prices -> u_1_prices`).
    The question is the one /objects/{id} asks: the owner rule, then
    `_object_permission_decision` for `execute`, against the same policy and
    subject the write was judged under. Decided from the id alone, so the
    answer says nothing about whether the object exists. The admin token
    (and an unenforced box, where only it can write) is not asked: the
    operator may point a route anywhere, and the run is still gated.
    """
    fields = _SITE_TARGET_FIELDS.get(collection)
    if fields is None or not permission_check.get("enforced") or _is_admin_caller(headers):
        return False
    refused: tuple[str, str] | None = None
    for field in fields:
        target = str(record.get(field) or "").strip()
        if not target:
            continue
        if _foreign_user_object(target, headers):
            refused = (field, target)
            break
        try:
            decision = _object_permission_decision(
                permission_check["subject"], object_permissions.EXECUTE,
                permission_check["policy"], target)
        except ValueError:
            refused = (field, target)
            break
        if not decision.allowed:
            refused = (field, target)
            break
    if refused is None and collection == object_site_routes.SITE_HOSTS_COLLECTION:
        prefix = str(record.get("prefix") or "").strip()
        if prefix and _site_prefix_reaches_foreign_namespace(prefix, headers):
            refused = ("prefix", prefix)
    if refused is None:
        return False
    field, target = refused
    await _send_json(
        send,
        {
            "status": "error",
            "error": (
                f"{field} names {target!r}, which you may not put on a URL: a "
                "site route may only point at an object its writer may run "
                f"through /objects/{{id}}, and at a user object only when its "
                "writer owns it. Nothing was written."
            ),
            "code": "forbidden",
            "field": field,
        },
        status=403,
    )
    return True


async def _refuse_unreachable_relations(
    send,
    *,
    collection: str,
    record: dict[str, Any],
    existing: dict[str, Any] | None,
    permission_check: dict[str, Any],
) -> bool:
    """Refuse a write that points a relation at a record the writer may not
    act on. True when a refusal has been sent.

    The rules decide who may write THIS row; until this check nothing asked
    whether the writer may touch the row it points at. A registered user's
    refund needed only its own owner_id to be theirs, so any signed-in user
    could refund any customer's payment (and record a payment against any
    invoice, a line on any order, a stock move on any product): the child
    is the writer's, the money it moves is someone else's. A relation that
    declares `requires` now has its target read under the same policy for
    the same subject, and the write goes ahead only if the engine would let
    that subject `read` it and, for `update`, `update` it -- the record API's
    answer for the target row, owner fallback included.

    Checked on create for every such relation with a value, and on update
    for each one whose value changes (a row may keep pointing where it was
    allowed to point). Only when enforcement is on: with it off, only the
    admin token gets in, and an admin is allowed by the engine anyway.
    Fails closed: a target that cannot be read is 503, a policy that cannot
    be evaluated 500. A target the writer may not even read is answered
    exactly like a missing one (the 400 relation validation gives), so this
    is no oracle for which ids exist. A missing target is left to that
    validation.

    Trusted server-side writers (actions, the daemon, webhooks) write
    through object_records and never reach this: an action that writes a
    row with a pointer it took from the request asks the same question
    through object_access.Access.relation_refusal, which is this check
    (docs/permissions-model.md, "Objects That Read Storage Directly").
    """
    if not permission_check.get("enforced"):
        return False
    refusal = object_access.relation_refusal(
        collection,
        record,
        subject=permission_check["subject"],
        policy=permission_check["policy"],
        base_dir=_data_dir(),
        existing=existing,
    )
    if refusal is None:
        return False
    status, body = refusal
    await _send_json(send, body, status=status)
    return True


async def _apply_before_write_hook(
    send,
    headers: dict[str, str],
    *,
    collection: str,
    action: str,
    record: dict[str, Any],
    existing: dict[str, Any] | None,
    changes: dict[str, Any],
) -> dict[str, Any] | None:
    """Run the collection's pre-write hook and return the record to persist.

    Returns None when a response has already been sent (the hook rejected the
    write, or the hook itself failed). The contract
    (plan/pre-write-hook-spec.md): the hook object's BEFORE_WRITE(request)
    receives {collection, action, record, existing, changes, subject} and
    returns None/{} to allow, {"error", "status"?} to reject (4xx, or 503
    for a read it could not make; its own message), or {"record": {...}} to transform.

    `action` is "create", "update" or "delete":
    - create: `record` is the row to be written, `existing` is None,
      `changes` is the same row.
    - update: `existing` is the stored row before this write, `record` is
      that row with the caller's changes applied, `changes` is only what
      the caller sent.
    - delete: `existing` is the row about to go, `record` is the same row
      (the row being acted on, as the permission check sees it), `changes`
      is {}. A hook may allow or reject a delete. It may NOT transform
      one: there is nothing to persist, so {"record": ...} in answer to a
      delete means the hook decided about some other question, and is
      treated like any other non-contract answer (500, nothing deleted).
      Before deletes reached hooks at all, a rule such as "approved time
      is frozen" held against an edit and not against removing the row.

    `existing` (and so `record` on update and delete) is read BEFORE the
    write lock, so a hook's check is advisory against a concurrent writer.
    "This value appears once" is a schema `unique` constraint and "this
    record is settled" a schema `locked_when` rule; object_records
    enforces both inside the lock.

    Ordering and safety:
    - Runs AFTER permission/field checks -- a denied subject never reaches the
      hook, so a hook side effect can't leak that a write was attempted.
    - Fails CLOSED: declared-but-missing, raising, or non-contract hooks
      reject the write with 500 -- a validation gate that silently passes on
      error is not a gate.
    - Transforms cannot touch id/owner_id/read-only/computed fields
      (_hook_protected_fields), and the transformed record still goes through
      full schema validation in the persist call.
    - Executes in-process through the same path as any object
      (object_execution.execute_object + the execution log), so hook runs are
      observable like every other object run. Trusted server-side writers
      (daemon, migrations, seed-merge) call object_records directly and bypass
      hooks deliberately -- hooks gate the public write surface.
    """
    hook_id = _before_write_hook_id(collection)
    if hook_id is None:
        return record

    subject = _permission_subject(headers)
    payload = {
        "collection": collection,
        "action": action,
        "record": dict(record),
        "existing": dict(existing) if existing is not None else None,
        "changes": dict(changes),
        "subject": {"user_id": subject.user_id, "roles": list(subject.roles or ())},
    }
    execution_request = object_execution.ObjectExecutionRequest(
        object_id=hook_id,
        method=_HOOK_METHOD,
        payload=payload,
        correlation_id=object_correlation.current_correlation_id(),
    )
    try:
        result = object_execution.execute_object(_runtime, execution_request)
        _append_execution_log(result)
    except Exception:
        result = None

    async def _fail() -> None:
        await _send_json(
            send,
            {
                "status": "error",
                "error": f"Pre-write hook failed: {hook_id}",
                "code": "hook_failed",
            },
            status=500,
        )

    if result is None or not result.ok:
        await _fail()
        return None
    outcome = result.result
    if outcome is None or outcome == {}:
        return record
    if not isinstance(outcome, dict):
        await _fail()
        return None
    error_message = outcome.get("error")
    if error_message:
        try:
            status = int(outcome.get("status") or 400)
        except (TypeError, ValueError):
            status = 400
        # A refusal is a 4xx, or a 503 for "I could not read what I gate on"
        # (validation-and-logic.md): the client should retry that, not fix
        # its input. Nothing else is relayed -- a hook does not get to say
        # 200, 3xx or 500 for a write it refused.
        if not (400 <= status <= 499 or status == 503):
            status = 400
        await _send_json(
            send,
            {"status": "error", "error": str(error_message), "code": "hook_rejected"},
            status=status,
        )
        return None
    transformed = outcome.get("record")
    if transformed is None:
        return record
    if action == "delete" or not isinstance(transformed, dict):
        await _fail()
        return None
    final = dict(transformed)
    for name in _hook_protected_fields(collection):
        if name in record:
            final[name] = record[name]
        else:
            final.pop(name, None)
    return final


async def _delete_allowed_by_hook(
    send,
    headers: dict[str, str],
    *,
    collection: str,
    existing: dict[str, Any],
) -> bool:
    """Ask the collection's pre-write hook about a delete (already
    permission-checked). False when a response has been sent: the hook
    refused, failed, or answered with a transform.

    One function so that every surface that deletes a record on a caller's
    behalf (the collection route, /api/files, WebDAV) asks the same way.
    """
    hooked = await _apply_before_write_hook(
        send,
        headers,
        collection=collection,
        action="delete",
        record=existing,
        existing=existing,
        changes={},
    )
    return hooked is not None


async def _handle_collection_record_create(
    send,
    collection: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    outcome = await _gated_create(
        headers,
        collection=collection,
        parse=lambda: _record_payload_from_body(body, require_id=True),
        now=datetime.now(timezone.utc),
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return
    await _send_json(
        send,
        {
            "status": "ok",
            "collection": collection,
            "record": outcome.answer,
        },
        status=201,
    )


async def _handle_collection_record(
    send,
    method: str,
    collection: str,
    record_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method == "GET":
        await _handle_collection_record_get(send, collection, record_id, headers)
        return

    if method == "PUT":
        await _handle_collection_record_update(send, collection, record_id, body, headers)
        return

    if method == "DELETE":
        await _handle_collection_record_delete(send, collection, record_id, headers)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_collection_record_get(
    send,
    collection: str,
    record_id: str,
    headers: dict[str, str],
) -> None:
    if not _permission_enforcement_enabled():
        # Off and audit alike (see _send_unenforced_gate_error); audit mode
        # still logs the decision for the callers who pass.
        gate_error = _admin_token_gate_error(
            headers,
            f"Collection record detail requires {ADMIN_TOKEN_ENV}.",
        )
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return
    else:
        # Decide at the collection level before looking the record up, as the
        # write routes do (_record_write_denied_before_lookup). Looking it up
        # first answered 403 for an id that exists and 404 for one that does
        # not, to callers who may read neither; with a broken policy, a
        # collection with no schema file even answered the parse error as a 400.
        if await _collection_permission_check(
            send, headers, object_permissions.READ, collection=collection, method="GET"
        ) is None:
            return

    try:
        record = object_records.get_collection_record(
            collection,
            record_id,
            base_dir=_data_dir(),
        )
    except object_collections.InvalidCollectionNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_records.InvalidRecordIdError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (object_collections.CollectionNotFoundError, object_records.RecordNotFoundError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    # 63: fingerprint the FULL stored record, before any field-visibility
    # policy trims it -- the write-side precondition (update_collection_record,
    # inside the lock) compares against the full surfaced row, so the token
    # a caller reads here must be computed over the same full record for the
    # two to agree. A caller who can't see a field still gets a `_rev` that
    # depends on it, which only ever fails CLOSED (a hidden-field change 409s
    # them conservatively). It is KEYED (client_record_rev): an unkeyed hash
    # of the full row let a caller who sees every other field hash each
    # candidate value of a hidden one and compare.
    rev = object_records.client_record_rev(collection, record, base_dir=_data_dir())

    if _permission_checks_enabled():
        permission_check = await _collection_permission_check(
            send,
            headers,
            object_permissions.READ,
            collection=collection,
            method="GET",
            record=record,
            # A row the caller may not read answers like a missing one.
            deny_as_not_found=f"Record not found: {collection}/{record_id}",
        )
        if permission_check is None:
            return
        if permission_check["enforced"]:
            try:
                record = _apply_record_field_policy(
                    record,
                    permission_check["decision"],
                    collection=collection,
                    subject=permission_check["subject"],
                    policy=permission_check["policy"],
                )
            except ValueError as exc:
                await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
                return

    await _send_json(
        send,
        {
            "status": "ok",
            "collection": collection,
            "record": record,
            # Sibling metadata, never merged into record fields (must never
            # collide with a schema field or appear on write-back).
            object_records.REV_FIELD: rev,
        },
    )


async def _handle_collection_record_update(
    send,
    collection: str,
    record_id: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    def parse() -> tuple[dict[str, Any], str | None]:
        changes = _record_payload_from_body(body)
        # 63: the optimistic-concurrency precondition. HTTP callers send it
        # as an `If-Match` header; the MCP bridge (no header channel) sends
        # it as a reserved `expected_rev` body key. Both are stripped here so
        # neither -- nor a `_rev` a client round-tripped back from a
        # full-record read -- is ever treated as a field write. Header wins
        # if both are present.
        expected_rev = headers.get("if-match")
        body_expected = changes.pop("expected_rev", None)
        changes.pop(object_records.REV_FIELD, None)
        if expected_rev is None and isinstance(body_expected, str):
            expected_rev = body_expected
        if expected_rev is not None:
            expected_rev = expected_rev.strip() or None
        return changes, expected_rev

    outcome = await _gated_update(
        headers,
        collection=collection,
        record_id=record_id,
        parse=parse,
        now=datetime.now(timezone.utc),
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return

    payload: dict[str, Any] = {
        "status": "ok",
        "collection": collection,
        "record": outcome.answer,
    }
    if outcome.readable:
        # 63: the new fingerprint after this write -- a caller doing a
        # read-modify-write loop uses it as the If-Match for its next PUT
        # without a separate GET round-trip. Over the full stored row, as a
        # GET computes it; left out when a GET would not answer at all.
        payload[object_records.REV_FIELD] = object_records.client_record_rev(
            collection, outcome.record, base_dir=_data_dir())
    await _send_json(send, payload)


# ---------------------------------------------------------------------------
# The write path: one gated function per operation (_gated_create,
# _gated_update, _gated_delete) that every network route creating, updating
# or deleting a collection record calls. Each runs the steps of
# docs/dron-write-semantics.md for its operation, in the order stated there,
# and returns either a _WriteRefusal (the answer, never written) or a
# _WriteDone (the stored row and the row as this caller may read it). A
# route parses its request, calls one of them and formats the answer; none
# calls object_records' writers itself (tests/test_write_path_guard.py).
#
# A route that must ask a step earlier than the function would, because it
# has its own steps in between (WebDAV looks a file up by name, checks its
# preconditions and quota), asks it through the same helper and says so
# (collection_asked=True, row_asked=True). Where routes differ for no reason
# of their own and making them agree would change an answer, the difference
# is kept and marked "kept difference" below.
# ---------------------------------------------------------------------------


class _WriteRefusal(_HeldResponse):
    """A refused write, as its route answers it.

    The gate helpers answer through a `send`; this is the `send` the gated
    functions hand them, so a refusal is exactly the response the route
    used to send itself: `status`, `headers` and the JSON body, whose
    `error`, `code` and other keys `payload` gives. `exc` is the storage
    exception behind a refusal from the write itself (None for a gate's).
    Nothing was written when one is returned (S60).
    """

    def __init__(self) -> None:
        super().__init__()
        self.exc: BaseException | None = None

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.body or b"{}")


@dataclasses.dataclass
class _WriteDone:
    """A write that landed: the stored row (for a delete, the row removed)
    and, when the route asked for it, the row as this caller's GET would
    show it (_record_for_write_answer)."""

    record: dict[str, Any]
    answer: dict[str, Any] | None = None
    readable: bool = False


def _plain_refusal(status: int):
    return lambda exc: (status, {"status": "error", "error": str(exc)})


def _conflict_refusal(exc):
    # 63: the record changed since the caller read it -- no write, no side
    # effects. The caller re-GETs to see current state (and its new `_rev`)
    # and retries; the server does not echo the current row here. Also
    # RecordChangedError: changed since THIS request's gates read it (S52).
    return 409, {"status": "error", "error": str(exc), "code": "conflict"}


def _unique_refusal(exc):
    # Names the constraint, never the id of the row holding the key (S43).
    return 409, {"status": "error", "error": str(exc), "code": "unique_violation",
                 "fields": exc.fields, "scope": exc.scope}


def _check_refusal(exc):
    # A schema `locked_checks` entry refused (409 check_refused, or the 4xx
    # the check chose), could not decide (503 check_unavailable: retry), or
    # broke its contract (500 check_failed). The message is the check's own.
    return exc.status, {"status": "error", "error": str(exc), "code": exc.code, "check": exc.check}


def _locked_refusal(exc):
    # `fields`: the frozen fields the update tried to change (empty for a delete).
    return 409, {"status": "error", "error": str(exc), "code": "record_locked", "fields": exc.fields}


def _not_primary_refusal(exc: Exception) -> tuple[int, dict[str, Any]]:
    """409 for a write this box does not take: a collection it follows
    (object_replication.FollowerReadOnlyError) names the collection and the
    primary to write to; any other NotPrimaryError (a box whose
    replication/state.json is not the primary's) names what state.json says."""
    if isinstance(exc, object_replication.FollowerReadOnlyError):
        return 409, {"status": "error", "error": str(exc), "code": "follower_read_only",
                     "collection": exc.stream, "primary": exc.primary}
    if isinstance(exc, object_replication_journal.NewerPrimarySeenError):
        return 409, {"status": "error", "error": str(exc), "code": "newer_primary_seen",
                     "primary": exc.peer, "epoch": exc.epoch}
    primary = None
    role = None
    try:
        state = object_replication_journal.read_state(_data_dir()) or {}
        role = state.get("role")
        fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
        named = fenced_by.get("primary") if role == "fenced" else state.get("primary")
        primary = named if isinstance(named, str) else None
    except Exception:  # noqa: BLE001 - the refusal stands without the URL
        pass
    return 409, {"status": "error", "error": str(exc), "code": "not_primary",
                 "role": role, "primary": primary}


def _held_or_not_primary(message: str) -> Exception:
    """The refusal for a box that is not the primary here: the newer
    primary's hold when that is why (409 newer_primary_seen)."""
    try:
        state = object_replication_journal.read_state(_data_dir()) or {}
        if object_replication_journal.held_for_newer_primary(state):
            return object_replication_journal.NewerPrimarySeenError(state["newer_primary_seen"])
    except Exception:  # noqa: BLE001 - the plain refusal stands
        pass
    return object_replication_journal.NotPrimaryError(message)


def _replication_not_primary_here() -> bool:
    """Replication is on and state.json says this box is not the primary
    (fenced, or a follower whose environment does not say so)."""
    if not object_replication_journal.enabled():
        return False
    return object_replication.not_primary_here(_data_dir()) is not None


def _follower_refusal(what: str) -> dict[str, Any]:
    primary = object_replication.primary_url()
    return {"status": "error",
            "error": f"This box is a follower; {what}" + (f" at {primary}" if primary else ""),
            "code": "follower_read_only", "primary": primary}


_FOLLOWER_REFUSED_RE = re.compile(
    r"^\S+ failed for object [^:\s]+: (?:" + object_replication.FollowerReadOnlyError.__name__
    + "|" + object_replication_journal.NotPrimaryError.__name__ + "): ")


_ROW_REFUSED_RE = re.compile(
    r"^\S+ failed for object [^:\s]+: " + object_records.RowRefusedError.__name__ + ": ")
_ROW_REFUSED_ANSWER = ("A required condition refuses the row this would write, so nothing "
                       "was written.")


_POLICY_UNREADABLE_RE = re.compile(
    r"^\S+ failed for object [^:\s]+: " + object_access.PolicyUnreadableError.__name__ + ": ")


def _object_policy_unreadable(error) -> bool:
    """The object's run ended in object_access.PolicyUnreadableError: it
    asked Access for the caller's require fence and the policy could not
    be read (raised directly, or wrapped by the runtime)."""
    if error is None:
        return False
    return (error.type == object_access.PolicyUnreadableError.__name__
            or bool(_POLICY_UNREADABLE_RE.match(error.message or "")))


_EVIDENCE_FENCED_RE = re.compile(
    r"^\S+ failed for object [^:\s]+: " + object_access.EvidenceFencedError.__name__ + ": ")
_EVIDENCE_FENCED_ANSWER = ("A required condition hides records this decision depends on, so "
                           "nothing was done.")


def _object_evidence_fenced(error) -> bool:
    """The object's run ended in object_access.EvidenceFencedError: a gate
    it runs (a ceiling, an "already done" check, a capacity) depends on rows
    a require rule fences from the caller, so it refused rather than decide
    on part of its evidence (raised directly, or wrapped by the runtime)."""
    if error is None:
        return False
    return (error.type == object_access.EvidenceFencedError.__name__
            or bool(_EVIDENCE_FENCED_RE.match(error.message or "")))


def _object_row_refused(error) -> bool:
    """The object's run ended in object_records.RowRefusedError: a write it
    made passed ``row_check=access.row_check(...)`` and the row as stored
    would be outside a require rule (raised directly, or wrapped by the
    runtime as for _follower_write_refused)."""
    if error is None:
        return False
    return (error.type == object_records.RowRefusedError.__name__
            or bool(_ROW_REFUSED_RE.match(error.message or "")))


def _follower_write_refused(error) -> bool:
    """The object's run ended in FollowerReadOnlyError: raised directly, or
    wrapped by the runtime (in process, pool or sandbox) as
    "<METHOD> failed for object <id>: FollowerReadOnlyError: ..."."""
    if error is None:
        return False
    names = (object_replication.FollowerReadOnlyError.__name__,
             object_replication_journal.NotPrimaryError.__name__)
    return error.type in names or bool(_FOLLOWER_REFUSED_RE.match(error.message or ""))


def _storage_failure(verb: str):
    return lambda exc: (500, {"status": "error", "error": f"Could not {verb} collection record: {exc}"})


# What the record API answers for each exception a write raises (S61), in
# the order they are tried. An exception no entry names is not caught.
def _row_refused(exc) -> tuple[int, dict[str, Any]]:
    return 403, {"status": "error", "error": str(exc), "code": "forbidden"}


_CREATE_STORAGE_ANSWERS: tuple = (
    (object_replication_journal.NotPrimaryError, _not_primary_refusal),
    (object_records.RowRefusedError, _row_refused),
    (object_collections.InvalidCollectionNameError, _plain_refusal(400)),
    (object_collections.CollectionNotFoundError, _plain_refusal(404)),
    (object_records.DuplicateRecordIdError, _plain_refusal(409)),
    (object_records.UniqueConstraintError, _unique_refusal),
    (object_records.CheckRefusedError, _check_refusal),
    (object_records.TransitionNotAllowedError,
     lambda exc: (403, {"status": "error", "error": str(exc), "code": "forbidden"})),
    ((object_records.InvalidRecordIdError, object_records.InvalidRecordPayloadError), _plain_refusal(400)),
    (ValueError, _plain_refusal(400)),
    (OSError, _storage_failure("save")),
)
_UPDATE_STORAGE_ANSWERS: tuple = (
    (object_replication_journal.NotPrimaryError, _not_primary_refusal),
    (object_records.RowRefusedError, _row_refused),
    (object_records.RecordNotFoundError, _plain_refusal(404)),
    (object_records.VersionConflictError, _conflict_refusal),
    (object_records.UniqueConstraintError, _unique_refusal),
    (object_records.CheckRefusedError, _check_refusal),
    (object_records.RecordLockedError, _locked_refusal),
    (object_records.TransitionNotAllowedError,
     lambda exc: (403, {"status": "error", "error": str(exc), "code": "forbidden"})),
    ((object_records.InvalidRecordIdError, object_records.InvalidRecordPayloadError), _plain_refusal(400)),
    (ValueError, _plain_refusal(400)),
    (OSError, _storage_failure("save")),
)
_DELETE_STORAGE_ANSWERS: tuple = (
    (object_replication_journal.NotPrimaryError, _not_primary_refusal),
    (object_records.RecordNotFoundError, _plain_refusal(404)),
    (object_records.VersionConflictError, _conflict_refusal),
    (object_records.RecordLockedError, _locked_refusal),
    (object_records.CheckRefusedError, _check_refusal),
    (object_records.InvalidRecordIdError, _plain_refusal(400)),
    (ValueError, _plain_refusal(400)),
    (OSError, _storage_failure("delete")),
)


async def _storage_write(
    out: _WriteRefusal,
    answers: tuple,
    write: Callable[[], dict[str, Any]],
) -> dict[str, Any] | None:
    """Run one object_records write; on an exception `answers` names, put
    its answer in `out` and return None. Any other exception propagates. A
    route's own answers come first in `answers` (see _remove_user_file)."""
    try:
        return write()
    except Exception as exc:
        for types, answer in answers:
            if isinstance(exc, types):
                if answer is None:
                    raise
                out.exc = exc
                status, body = answer(exc)
                await _send_json(out, body, status=status)
                return None
        raise


async def _write_landed(
    headers: dict[str, str],
    *,
    collection: str,
    record_id: str,
    record: dict[str, Any],
    now: datetime,
    publish: bool,
    shape_answer: bool,
) -> _WriteDone:
    """What follows a write that landed: the change event, and the row as
    this caller may read it (never the stored row itself:
    docs/http-api-contract.md, "Write answers")."""
    if publish:
        # object_records already durably appended the attributed change
        # (universal attribution); this only re-reads it so realtime/handler/
        # event-bus fan-out can use the real persisted change_id/timestamp.
        # A read failure here is not fatal -- the change itself is already
        # safely on disk -- so it only costs this one best-effort publish.
        change = _record_change_for_publish(collection, record_id)
        if change is not None:
            _publish_record_change_event(change, record=record)
    if not shape_answer:
        return _WriteDone(record)
    answer, readable = _record_for_write_answer(record, headers, collection=collection, now=now)
    return _WriteDone(record, answer, readable)


def _final_row_require_check(permission_check: dict[str, Any], action: str, *,
                             collection: str, now: datetime):
    """The require rules, asked again of the row exactly as storage would
    write it, under its lock: after the pre-write hook and the computed
    fields, either of which can change a field a require judges after every
    gate above has passed. None (nothing to ask) when permissions are not
    enforced or the policy holds no require rule; an admin role passes."""
    if not permission_check.get("enforced"):
        return None
    subject, policy = permission_check["subject"], permission_check["policy"]
    if not object_permissions.has_require_rules(policy):
        return None

    def check(row: Mapping[str, Any]) -> str | None:
        try:
            unmet = object_permissions.failing_require(
                subject, action, policy=policy, collection=collection, record=row, now=now)
        except ValueError:
            return "The permission policy cannot be read, so this write cannot be checked. Nothing was written."
        if unmet is None:
            return None
        return (f"{unmet.reason or 'The row does not meet a required condition'} "
                "(as it would be stored, after the collection's hook and computed fields). "
                "Nothing was written.")
    return check


def _transition_policy(permission_check: dict[str, Any]) -> object_permissions.PermissionPolicy:
    """The policy a transition guard's principal reads `user_roles` from.

    Under enforcement, the one the decision was made with. Otherwise the
    write was let through by the admin token gate, whose check carries a
    stand-in public policy with no `user_roles`; guards are judged in every
    mode, so they get the box's real policy, as Access.transition_guards()
    gives a package object (DRON A6 review, LOW-3). A policy that cannot be
    read leaves the stand-in: the subject's own roles only, fewer, never
    more."""
    if permission_check.get("enforced"):
        return permission_check["policy"]
    try:
        return object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError, TypeError):
        return permission_check["policy"]


async def _gated_create(
    headers: dict[str, str],
    *,
    collection: str,
    now: datetime,
    values: dict[str, Any] | None = None,
    parse: Callable[[], dict[str, Any]] | None = None,
    sent_fields: list[str] | None = None,
    publish: bool = True,
    shape_answer: bool = True,
    storage_answers: tuple = (),
) -> "_WriteRefusal | _WriteDone":
    """A create of one record, steps 1-12 of docs/dron-write-semantics.md.

    The record is `values`, or what `parse` returns from the request body
    at step 1, before any permission question (S10, an open question): a
    ValueError it raises is the 400. `sent_fields` are the keys the client
    chose, which field permissions are asked about (S14); by default every
    key of the record as sent, before step 2 stamps an owner. A route that
    composes the record itself (a file upload) names the keys it filled on
    the caller's behalf. `storage_answers` come before the record API's
    answers to a storage exception (S61).
    """
    out = _WriteRefusal()
    # 1: parse.
    if parse is not None:
        try:
            values = parse()
        except ValueError as exc:
            await _send_json(out, {"status": "error", "error": str(exc)}, status=400)
            return out
    assert values is not None
    record_payload = values

    # 2: ownership on create (docs/permissions-model.md, "Who owns a record
    # you create"). For a person signed in (a session or one of their API
    # keys) on a collection that declares owner_id:
    #
    # - owner_id omitted or blank: the row is the caller's, stamped HERE,
    #   before the permission check, so a rule filtered on
    #   `owner_id: $user_id` judges the row the caller will actually own.
    #   Stamped after the check (as it was), the same create was refused
    #   with "no matching role rule" -- the rule was asked about a row with
    #   no owner -- while the docs told authors to send their own id.
    # - owner_id names the caller: unchanged.
    # - owner_id names somebody else: kept exactly as sent and refused,
    #   unless an `on_behalf` rule (or an admin role) lets this caller enter
    #   records for others -- step 4. It used to be overwritten with the
    #   caller's id and answered 201, so a treasurer recording a donor's
    #   donation was told it worked and the donor never owned it. A server
    #   never silently changes a value the client sent.
    #
    # The admin token is not a person (_signed_in_user_id is None): seeding
    # and migration set owner_id deliberately and it is kept as sent.
    owner = _signed_in_user_id(headers)
    owned_collection = bool(owner) and _collection_has_owner_field(collection)
    if sent_fields is None:
        sent_fields = list(record_payload.keys())
    if owned_collection and str(record_payload.get("owner_id") or "").strip() == "":
        record_payload = {**record_payload, "owner_id": owner}

    # 3: permission to create the record as sent.
    permission_check = await _authorize_collection_write(
        out,
        headers,
        object_permissions.CREATE,
        collection=collection,
        method="POST",
        record=record_payload,
        gate_message=f"Collection record writes require {ADMIN_TOKEN_ENV}.",
        now=now,
    )
    if permission_check is None:
        return out

    # 4: an owner_id naming someone else (S13).
    write_decisions = (permission_check["decision"],)
    if owned_collection and str(record_payload.get("owner_id")) != owner:
        try:
            on_behalf = object_permissions.check_create_on_behalf(
                permission_check["subject"],
                policy=permission_check["policy"] if permission_check["enforced"] else None,
                collection=collection,
                record=record_payload,
                now=now,
            )
        except ValueError as exc:
            await _send_json(
                out,
                {"status": "error", "error": f"Permission policy is invalid: {exc}"},
                status=500,
            )
            return out
        if not on_behalf.allowed:
            await _send_json(
                out,
                {
                    "status": "error",
                    "error": (
                        "owner_id names another user. A record you create is yours: "
                        "leave owner_id out (or send your own id) to own it, or have "
                        "your role granted create with \"on_behalf\": true to enter "
                        "records for others. Nothing was written."
                    ),
                    "code": "forbidden",
                    "field": "owner_id",
                },
                status=403,
            )
            return out
        # Under dron-1 the on_behalf grant's field lists bound this create
        # as well as the create rule's (A3); legacy reads neither.
        write_decisions += (on_behalf,)

    # 5: field permissions on what the client sent: an owner_id stamped at
    # step 2 is the server's write, and a schema that makes owner_id
    # server-only (thread_comments) must not refuse it.
    # `creating`: a field that declares set_on_create may be sent here by
    # a caller for whom it is `read`. This is the only caller that says so.
    if permission_check["enforced"] and await _refuse_denied_fields(
        out, collection, sent_fields, permission_check=permission_check, record=record_payload,
        creating=True, decisions=write_decisions,
    ):
        return out

    # 6: relation.requires on every pointer with a value (S15).
    if await _refuse_unreachable_relations(
        out,
        collection=collection,
        record=record_payload,
        existing=None,
        permission_check=permission_check,
    ):
        return out

    # 7: the package's pre-write hook (S16, S19).
    hooked = await _apply_before_write_hook(
        out,
        headers,
        collection=collection,
        action="create",
        record=record_payload,
        existing=None,
        changes=record_payload,
    )
    if hooked is None:
        return out

    # A site route or host may only point at an object its writer may run;
    # judged after the hook, on the row that would be stored.
    if await _refuse_unrunnable_site_target(
        out, headers, collection=collection, record=hooked, permission_check=permission_check
    ):
        return out

    # 8-12: storage; the duplicate id, `unique` and `locked_checks` under its lock.
    record = await _storage_write(
        out,
        storage_answers + _CREATE_STORAGE_ANSWERS,
        lambda: object_records.create_collection_record(
            collection,
            hooked,
            base_dir=_data_dir(),
            actor=_record_change_actor(headers),
            row_check=_final_row_require_check(permission_check, object_permissions.CREATE,
                                               collection=collection, now=now),
            # A state field created off its default is judged as the move
            # from the default (S27); the admin token is exempt, as in U5.
            transition_subject=(None if _request_is_operator(headers)
                                else permission_check["subject"]),
            transition_policy=_transition_policy(permission_check),
        ),
    )
    if record is None:
        return out
    return await _write_landed(
        headers, collection=collection, record_id=record["id"], record=record, now=now,
        publish=publish, shape_answer=shape_answer,
    )


async def _gated_update(
    headers: dict[str, str],
    *,
    collection: str,
    record_id: str,
    now: datetime,
    changes: dict[str, Any] | None = None,
    client_rev: str | None = None,
    parse: Callable[[], tuple[dict[str, Any], str | None]] | None = None,
    existing: dict[str, Any] | None = None,
    collection_asked: bool = False,
    publish: bool = True,
    shape_answer: bool = True,
) -> "_WriteRefusal | _WriteDone":
    """An update of one record, steps U1-U18 of docs/dron-write-semantics.md.

    The submitted values are `changes` and `client_rev` (If-Match /
    expected_rev), or `parse`, which returns both from the request body
    and is called at U2, after the collection question (S10): a ValueError
    it raises is the 400. `existing` is the row the route already looked
    up (WebDAV finds a file by name); without it U3 looks `record_id` up.
    collection_asked: the route asked U1 itself, through
    _record_write_denied_before_lookup, before a lookup of its own.

    Every gate after U3 judges `existing`, read before the write lock: they
    load the policy, read other collections and run the package's hook,
    which must not run under this collection's file lock. The write is
    therefore told which row was judged (`judged_rev`) and refuses with a
    retryable 409 conflict if the row under the lock is any other (S52;
    object_records.RecordChangedError).
    """
    out = _WriteRefusal()
    # U1: may this caller update this collection at all (no record yet)?
    if not collection_asked and await _record_write_denied_before_lookup(
        out, headers, object_permissions.UPDATE, collection=collection, now=now
    ):
        return out

    # U2 parse, U3 look the record up.
    try:
        if parse is not None:
            changes, client_rev = parse()
        if existing is None:
            existing = object_records.get_collection_record(collection, record_id, base_dir=_data_dir())
    except ValueError as exc:
        await _send_json(out, {"status": "error", "error": str(exc)}, status=400)
        return out
    except (object_collections.CollectionNotFoundError, object_records.RecordNotFoundError) as exc:
        await _send_json(out, {"status": "error", "error": str(exc)}, status=404)
        return out
    assert changes is not None
    if not _concurrency_enabled():
        client_rev = None  # flag off: precondition ignored, last-write-wins

    judged_rev = object_records.compute_record_rev(existing)
    candidate = dict(existing)
    candidate.update(changes)
    candidate["id"] = record_id

    # U4: the stored row; under enforcement, also the row as it would be.
    permission_check = await _authorize_collection_write(
        out,
        headers,
        object_permissions.UPDATE,
        collection=collection,
        method="PUT",
        record=existing,
        gate_message=f"Collection record writes require {ADMIN_TOKEN_ENV}.",
        now=now,
    )
    if permission_check is None:
        return out
    # Both decisions bound the keys sent under dron-1 (U6, A3).
    write_decisions = (permission_check["decision"],)
    if _permission_enforcement_enabled():
        permission_check = await _authorize_collection_write(
            out,
            headers,
            object_permissions.UPDATE,
            collection=collection,
            method="PUT",
            record=candidate,
            gate_message=f"Collection record writes require {ADMIN_TOKEN_ENV}.",
            now=now,
        )
        if permission_check is None:
            return out
        write_decisions += (permission_check["decision"],)

    # U5: a changed owner_id (S13).
    if await _refuse_owner_change(
        out,
        headers,
        collection=collection,
        existing=existing,
        changes=changes,
        candidate=candidate,
        permission_check=permission_check,
        now=now,
    ):
        return out

    # U6: field permissions on every key sent (S14).
    if permission_check["enforced"] and await _refuse_denied_fields(
        out, collection, changes.keys(), permission_check=permission_check, record=candidate,
        decisions=write_decisions,
    ):
        return out

    # U7: relation.requires on every pointer whose value changes (S15).
    if await _refuse_unreachable_relations(
        out,
        collection=collection,
        record=candidate,
        existing=existing,
        permission_check=permission_check,
    ):
        return out

    # U8: the package's pre-write hook (S16, S19).
    hooked = await _apply_before_write_hook(
        out,
        headers,
        collection=collection,
        action="update",
        record=candidate,
        existing=existing,
        changes=changes,
    )
    if hooked is None:
        return out
    if await _refuse_unrunnable_site_target(
        out, headers, collection=collection, record=hooked, permission_check=permission_check
    ):
        return out
    if hooked is not candidate:
        # Persist only the delta the hook produced on top of the caller's own
        # changes: update_collection_record treats every submitted key as a
        # field write, so echoing untouched read-only fields (created_at) back
        # through it would be rejected as read-only submissions. A change key
        # the hook dropped from its record is a cancelled change.
        final_changes = {k: v for k, v in changes.items() if k in hooked}
        for key, value in hooked.items():
            if key == "id":
                continue
            if key not in candidate or candidate.get(key) != value:
                final_changes[key] = value
        changes = final_changes

    # U9-U18: storage, under its lock.
    final = changes
    record = await _storage_write(out, _UPDATE_STORAGE_ANSWERS, lambda: object_records.update_collection_record(
        collection,
        record_id,
        final,
        base_dir=_data_dir(),
        actor=_record_change_actor(headers),
        transition_subject=permission_check["subject"],
        # DRON A6: a guard's principal reads policy-assigned roles from it.
        transition_policy=_transition_policy(permission_check),
        operator=_request_is_operator(headers),
        # A client's If-Match is compared against the keyed client rev,
        # never the unkeyed fingerprint (object_records.client_record_rev).
        expected_client_rev=client_rev,
        judged_rev=judged_rev,
        row_check=_final_row_require_check(permission_check, object_permissions.UPDATE,
                                           collection=collection, now=now),
    ))
    if record is None:
        return out
    return await _write_landed(
        headers, collection=collection, record_id=record_id, record=record, now=now,
        publish=publish, shape_answer=shape_answer,
    )


async def _gated_delete(
    headers: dict[str, str],
    *,
    collection: str,
    record_id: str,
    now: datetime,
    existing: dict[str, Any] | None = None,
    collection_asked: bool = False,
    row_asked: bool = False,
    publish: bool = True,
    shape_answer: bool = True,
    storage_answers: tuple = (),
) -> "_WriteRefusal | _WriteDone":
    """A delete of one record, S30 of docs/dron-write-semantics.md: the
    collection question, the lookup, the row permission, the hook, then
    under the lock the row again, the judged row (S52), `locked_when`,
    `locked_checks`, the tombstone.

    `existing` is the row the route already looked up. collection_asked /
    row_asked: the route asked that question itself, through the files'
    own decision (_user_files_collection_allowed, _user_file_allowed),
    before steps of its own. `storage_answers` come before the record
    API's answers to a storage exception (S61).
    """
    out = _WriteRefusal()
    if not collection_asked and await _record_write_denied_before_lookup(
        out, headers, object_permissions.DELETE, collection=collection, now=now
    ):
        return out

    if existing is None:
        try:
            existing = object_records.get_collection_record(collection, record_id, base_dir=_data_dir())
        except ValueError as exc:
            await _send_json(out, {"status": "error", "error": str(exc)}, status=400)
            return out
        except (object_collections.CollectionNotFoundError, object_records.RecordNotFoundError) as exc:
            await _send_json(out, {"status": "error", "error": str(exc)}, status=404)
            return out

    if not row_asked and await _authorize_collection_write(
        out,
        headers,
        object_permissions.DELETE,
        collection=collection,
        method="DELETE",
        record=existing,
        gate_message=f"Collection record writes require {ADMIN_TOKEN_ENV}.",
        now=now,
    ) is None:
        return out

    if not await _delete_allowed_by_hook(out, headers, collection=collection, existing=existing):
        return out

    # The permission and the hook judged `existing`, read before the lock:
    # refuse (409 conflict) if the row under the lock is another (S52).
    judged_rev = object_records.compute_record_rev(existing)
    record = await _storage_write(
        out,
        storage_answers + _DELETE_STORAGE_ANSWERS,
        lambda: object_records.delete_collection_record(
            collection,
            record_id,
            base_dir=_data_dir(),
            actor=_record_change_actor(headers),
            judged_rev=judged_rev,
        ),
    )
    if record is None:
        return out
    return await _write_landed(
        headers, collection=collection, record_id=record_id, record=record, now=now,
        publish=publish, shape_answer=shape_answer,
    )


# A grant another request revoked between this route's lookup and the lock
# is answered as the lookup answers a grant that is not there.
_SHARE_REVOKE_STORAGE_ANSWERS: tuple = (
    (object_records.RecordNotFoundError,
     lambda exc: (404, {"status": "error", "error": "Grant not found."})),
)


# How the file routes answered a storage failure of a file's delete before
# they shared the record API's write path, tried first. Kept differences:
# the record API answers an invalid id or another ValueError 400 and a disk
# error 500 with a JSON body; a file delete answered both 404 and let a disk
# error propagate. Neither is about who may delete what.
_FILE_DELETE_STORAGE_ANSWERS: tuple = (
    (object_replication_journal.NotPrimaryError, _not_primary_refusal),
    (object_records.VersionConflictError, _conflict_refusal),
    (object_records.RecordLockedError, _locked_refusal),
    (object_records.CheckRefusedError, _check_refusal),
    ((LookupError, ValueError), _plain_refusal(404)),
    (OSError, None),
)


# How the file routes answered a storage failure of a file's create before
# they shared the record API's write path, tried first. Kept differences:
# the not-installed sentence, a duplicate id as 400 (a fresh UUID; a hook
# may not change it), and a disk error left to propagate where the record
# API answers 500 with a JSON body.
_FILE_CREATE_STORAGE_ANSWERS: tuple = (
    (object_replication_journal.NotPrimaryError, _not_primary_refusal),
    (object_collections.CollectionNotFoundError,
     lambda exc: (404, {"status": "error",
                        "error": "The files collection is not installed (app-files package)."})),
    (object_records.UniqueConstraintError, _unique_refusal),
    (object_records.CheckRefusedError, _check_refusal),
    (ValueError, _plain_refusal(400)),
    (OSError, None),
)


async def _refuse_denied_fields(
    send,
    collection: str,
    submitted_fields,
    *,
    permission_check: dict[str, Any],
    record: dict[str, Any],
    creating: bool = False,
    decisions: tuple[object_permissions.PermissionDecision, ...] = (),
) -> bool:
    """Field permissions on the keys a write sends (S14): the 403 with
    `denied_fields`, or a 500 when the schema cannot be read. True when a
    refusal has been sent. Only asked under enforcement (by the caller).
    `creating` is for _gated_create alone (S14a, `set_on_create`).
    `decisions` are every allowed write decision the write passed; under
    dron-1 (A3) a key must pass each one's rule field lists too, and under
    legacy they are not read (object_field_permissions.denied_write_fields)."""
    try:
        denied_fields = _schema_denied_write_fields(
            collection,
            submitted_fields,
            subject=permission_check["subject"],
            policy=permission_check["policy"],
            record=record,
            creating=creating,
            decisions=decisions,
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return True
    if not denied_fields:
        return False
    await _send_json(
        send,
        {
            "status": "error",
            "error": _field_write_denied_message(denied_fields),
            "code": "forbidden",
            "denied_fields": denied_fields,
        },
        status=403,
    )
    return True


async def _handle_collection_record_delete(
    send,
    collection: str,
    record_id: str,
    headers: dict[str, str],
) -> None:
    outcome = await _gated_delete(
        headers, collection=collection, record_id=record_id, now=datetime.now(timezone.utc)
    )
    if isinstance(outcome, _WriteRefusal):
        await outcome.replay(send)
        return
    await _send_json(
        send,
        {
            "status": "ok",
            "collection": collection,
            "record": outcome.answer,
            "deleted": True,
        },
    )


async def _record_write_denied_before_lookup(
    send,
    headers: dict[str, str],
    action: str,
    *,
    collection: str,
    now: datetime | None = None,
) -> bool:
    """Deny unauthorized record writes before any record existence lookup.

    Without this, a 404 for a missing record would leak record-id existence to
    callers who are not allowed to write at all. Subjects allowed at the
    collection level (including row-filtered allows) proceed to the normal
    record-aware authorization.
    """
    if not _permission_enforcement_enabled():
        gate_error = _admin_token_gate_error(
            headers,
            f"Collection record writes require {ADMIN_TOKEN_ENV}.",
        )
        if gate_error is not None:
            status, message = gate_error
            await _send_json(send, {"status": "error", "error": message}, status=status)
            return True
        return False

    subject = _permission_subject(headers)
    policy, policy_error = _load_policy_for_request(headers)
    if policy is None:
        # This returned False ("not denied") and let the write go on to the
        # record lookup; a pre-check that cannot decide must refuse.
        await _send_policy_unavailable(send, headers, policy_error or "")
        return True
    try:
        decision = object_permissions.check_permission(
            subject,
            action,
            policy=policy,
            collection=collection,
            now=now,
        )
    except ValueError as exc:
        await _send_policy_unavailable(send, headers, _policy_unavailable_error(exc))
        return True

    if decision.allowed:
        return False

    await _send_json(
        send,
        {
            "status": "error",
            "error": decision.reason,
            "code": decision.code,
        },
        status=decision.http_status,
    )
    return True


async def _authorize_collection_write(
    send,
    headers: dict[str, str],
    action: str,
    *,
    collection: str,
    method: str,
    record: dict[str, Any],
    gate_message: str,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    if _permission_enforcement_enabled():
        return await _collection_permission_check(
            send,
            headers,
            action,
            collection=collection,
            method=method,
            record=record,
            now=now,
        )

    if _permission_audit_enabled():
        permission_check = await _collection_permission_check(
            send,
            headers,
            action,
            collection=collection,
            method=method,
            record=record,
            now=now,
        )
        if permission_check is None:
            return None

    gate_error = _admin_token_gate_error(headers, gate_message)
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return None

    return {
        "subject": _permission_subject(headers),
        "policy": object_permissions.PermissionPolicy(access_mode="public"),
        "decision": object_permissions.PermissionDecision.allow("admin token"),
        "enforced": False,
    }


async def _handle_schemas(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Schema listing requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        schemas = object_schemas.list_schemas(base_dir=_data_dir())
    except (OSError, ValueError) as exc:
        await _send_collection_names_error(send, headers, exc)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "schemas": schemas,
            "count": len(schemas),
        },
    )


async def _handle_schema_get(
    send,
    method: str,
    schema: str,
    headers: dict[str, str],
) -> None:
    await _handle_schema(send, method, schema, {}, b"", headers)


async def _handle_schema_meta(send, method: str, collection: str) -> None:
    """Public schema metadata for building UIs (form/list generators).

    Returns the *structure* only — field types, labels, enums, relations,
    validation, forms, views, search — never data. Records stay
    permission-gated; knowing a collection's field shape is not a leak, and
    it lets any surface (web, anonymous public pages, agents) render itself
    from the schema.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    try:
        schema = object_schemas.get_schema(collection, base_dir=_data_dir())
    except object_schemas.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (LookupError, ValueError):
        await _send_json(send, {"status": "error", "error": "Schema not found"}, status=404)
        return

    meta = {key: schema.get(key)
            for key in ("name", "title", "fields", "forms", "views", "search", "flow", "capabilities")}
    await _send_json(send, {"status": "ok", "schema": meta})


USER_PREFS_COLLECTION = "user_prefs"
FEATURE_FLAGS_COLLECTION = "feature_flags"
FLAG_PREF_PREFIX = "flag:"
_PREF_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _valid_pref_key(key: str) -> bool:
    """Route-safe key charset: no slashes, no whitespace, bounded length."""
    return isinstance(key, str) and bool(_PREF_KEY_RE.fullmatch(key))


def _read_user_prefs_or_empty() -> list[dict[str, str]]:
    try:
        return object_records.read_collection_records(
            USER_PREFS_COLLECTION, base_dir=_data_dir(), roots=get_object_roots()
        )
    except (
        object_collections.CollectionNotFoundError,
        object_collections.InvalidCollectionNameError,
        OSError,
        ValueError,
    ):
        return []


def _read_feature_flags_or_empty() -> list[dict[str, str]]:
    try:
        return object_records.read_collection_records(
            FEATURE_FLAGS_COLLECTION, base_dir=_data_dir(), roots=get_object_roots()
        )
    except (
        object_collections.CollectionNotFoundError,
        object_collections.InvalidCollectionNameError,
        OSError,
        ValueError,
    ):
        return []


def _own_user_prefs(fence) -> list[dict[str, str]]:
    """The user_prefs rows, through the caller's require fence when given
    (_route_fence): owner_id == caller is stricter than the allow rules,
    not than a require."""
    rows = _read_user_prefs_or_empty()
    return rows if fence is None else fence(USER_PREFS_COLLECTION, rows)


def _user_prefs_map(user_id: str, fence=None) -> dict[str, str]:
    """Collapse one user's own user_prefs rows to a key -> value map."""
    prefs: dict[str, str] = {}
    for row in _own_user_prefs(fence):
        if row.get("owner_id") == user_id and row.get("key"):
            prefs[row["key"]] = row.get("value", "")
    return prefs


def _find_user_pref(user_id: str, key: str, fence=None) -> dict[str, str] | None:
    for row in _own_user_prefs(fence):
        if row.get("owner_id") == user_id and row.get("key") == key:
            return row
    return None


def _upsert_user_pref(user_id: str, key: str, value: str, fence=None) -> dict[str, str]:
    """Create or update the caller's own user_prefs row for ``key``.

    ``user_id`` must come from the session-derived subject, never from
    client input -- this is the only thing that keeps prefs owner-scoped.
    """
    refused = "A required condition refuses this preference row. Nothing was written."
    # The caller's row for this key, fenced or not: a row a require fences
    # the caller out of must refuse the write, not be shadowed by a second
    # row for the same key.
    existing = _find_user_pref(user_id, key)
    if existing is not None and fence is not None and not fence(
            USER_PREFS_COLLECTION, [existing], object_permissions.UPDATE):
        raise object_records.RowRefusedError(refused)
    # The row as it would be stored, through the same fence: a require the
    # caller's own preference row does not meet refuses the write
    # (object_records.RowRefusedError, answered 403), and nothing is written.
    action = object_permissions.CREATE if existing is None else object_permissions.UPDATE
    row_check = None if fence is None else (
        lambda row: None if fence(USER_PREFS_COLLECTION, [row], action) else refused)
    if existing is not None:
        # write-path: the caller's own preference row, keyed by the session's identity
        return object_records.update_collection_record(
            USER_PREFS_COLLECTION,
            existing["id"],
            {"value": value},
            base_dir=_data_dir(),
            roots=get_object_roots(),
            actor=user_id,
            row_check=row_check,
        )
    # write-path: the caller's own preference row, keyed by the session's identity
    return object_records.create_collection_record(
        USER_PREFS_COLLECTION,
        {
            "id": object_ids.new_uuid4(),
            "owner_id": user_id,
            "key": key,
            "value": value,
        },
        base_dir=_data_dir(),
        roots=get_object_roots(),
        actor=user_id,
        row_check=row_check,
    )


def _resolve_flags(user_id: str | None, fence=None) -> dict[str, str]:
    """Effective flag values: instance feature_flags overlaid by the
    caller's own ``flag:<name>`` user_prefs entries.

    Resolution order is user override -> instance value, per
    docs/upgrade-and-customization.md Rule 5. Anonymous callers (user_id is
    None) only ever see the instance-wide values.
    """
    flags: dict[str, str] = {}
    for row in _read_feature_flags_or_empty():
        flag = row.get("flag")
        if flag:
            flags[flag] = row.get("value", "")
    if user_id is not None:
        for row in _own_user_prefs(fence):
            if row.get("owner_id") != user_id:
                continue
            key = row.get("key") or ""
            if key.startswith(FLAG_PREF_PREFIX):
                flags[key[len(FLAG_PREF_PREFIX):]] = row.get("value", "")
    return flags


async def _handle_prefs(send, method: str, headers: dict[str, str]) -> None:
    """GET /prefs -> the caller's own user_prefs rows collapsed to a map.

    Session-scoped by construction: the owner filter always comes from the
    caller's own identity, so this never needs the general collection
    permission engine. Anonymous callers get an empty map rather than a
    401 -- reading your own (empty) preferences is harmless.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    subject = _permission_subject(headers)
    prefs = {}
    if subject.user_id is not None:
        fence = await _route_fence(send, headers)
        if fence is _FENCE_ANSWERED:
            return
        prefs = _user_prefs_map(subject.user_id, fence)
    await _send_json(send, {"status": "ok", "prefs": prefs})


async def _handle_pref(
    send,
    method: str,
    key: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    """GET/PUT one preference for the caller, by key.

    Never accepts owner_id/user_id from the client -- the row is always
    looked up and written against the session-derived subject.
    """
    if method not in {"GET", "PUT"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not _valid_pref_key(key):
        await _send_json(send, {"status": "error", "error": "Invalid preference key"}, status=400)
        return

    subject = _permission_subject(headers)
    fence = None
    if subject.user_id is not None:
        fence = await _route_fence(send, headers)
        if fence is _FENCE_ANSWERED:
            return

    if method == "GET":
        row = _find_user_pref(subject.user_id, key, fence) if subject.user_id is not None else None
        if row is None:
            await _send_json(send, {"status": "error", "error": "Preference not found"}, status=404)
            return
        await _send_json(send, {"status": "ok", "key": key, "value": row.get("value", "")})
        return

    if subject.user_id is None:
        await _send_json(
            send,
            {"status": "error", "error": "Setting preferences requires a signed-in session."},
            status=401,
        )
        return

    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    value = payload.get("value")
    if not isinstance(value, str):
        await _send_json(
            send,
            {"status": "error", "error": "Request JSON field 'value' must be a string"},
            status=400,
        )
        return

    try:
        _upsert_user_pref(subject.user_id, key, value, fence)
    except object_records.RowRefusedError as exc:
        await _send_json(send, {"status": "error", "error": str(exc), "code": "forbidden"}, status=403)
        return
    except (
        object_collections.InvalidCollectionNameError,
        object_records.InvalidRecordIdError,
        object_records.InvalidRecordPayloadError,
        ValueError,
    ) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_collections.CollectionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except OSError as exc:
        await _send_json(
            send,
            {"status": "error", "error": f"Could not save preference: {exc}"},
            status=500,
        )
        return

    await _send_json(send, {"status": "ok", "key": key, "value": value})


async def _handle_flags(send, method: str, headers: dict[str, str]) -> None:
    """GET /api/flags -> effective feature flags for the caller.

    Public/session-aware like /api/schema: works anonymously (instance
    values only) and overlays the caller's own per-user overrides when
    signed in.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    subject = _permission_subject(headers)
    fence = None
    if subject.user_id is not None:
        fence = await _route_fence(send, headers)
        if fence is _FENCE_ANSWERED:
            return
    flags = _resolve_flags(subject.user_id, fence)
    await _send_json(send, {"status": "ok", "flags": flags})


async def _handle_activity(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    """GET /api/activity -> the caller's own recent activity feed.

    A thin read-only wrapper over object_activity.recent_activity, scoped to
    the signed-in caller's own changes (see that module's docstring for why
    v1 only does "your activity"). Unlike /prefs, which hands anonymous
    callers an empty map because reading your own (empty) preferences is
    harmless, a feed endpoint rejects anonymous callers outright -- there is
    no legitimate empty-but-still-answerable case here, only "no session".
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    session = _current_identity_session(headers)
    if session is None:
        await _send_json(
            send,
            {"status": "error", "error": "Activity requires a signed-in session."},
            status=401,
        )
        return

    try:
        limit = _query_int(query, "limit", default=50, minimum=1, maximum=200)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    readable = None
    if _permission_enforcement_enabled():
        # Titles come from what this caller may read of the row, not from the
        # whole snapshot (a field their schema or rule hides must not become
        # their feed's title).
        subject = _permission_subject(headers)
        access = object_access.Access(
            {"user_id": subject.user_id, "account_id": subject.account_id,
             "roles": list(subject.roles), "subscriptions": list(subject.subscriptions)},
            base_dir=_data_dir(),
        )
        readable = access.readable
    entries = object_activity.recent_activity(
        base_dir=_data_dir(), actor=session.user_id, limit=limit, readable=readable
    )
    await _send_json(send, {"status": "ok", "activity": entries})


_FENCE_ANSWERED = object()


async def _route_fence(send, headers: dict[str, str]):
    """The caller's require rules as a fence for a fold this server reads
    from storage itself (object_access.Access.fenced): an owner-scoped
    fold's owner_id == caller is stricter than the allow rules, never than
    a require, which may fence a caller out of some of their own rows.

    Like every rule on the record API, only when permissions are enforced:
    with enforcement off this is None (no fence) and the route answers as
    it did before require existed. The admin token is outside the policy
    and passes every require, as an admin role does: None. Enforced with a
    policy that cannot be read, it answers the server's usual 503
    (_send_policy_unavailable) and returns _FENCE_ANSWERED: an unreadable
    policy is not "no rows"."""
    if not _permission_enforcement_enabled() or _request_is_operator(headers):
        return None
    subject = _permission_subject(headers)
    access = object_access.Access(
        {"user_id": subject.user_id, "account_id": subject.account_id,
         "roles": list(subject.roles), "subscriptions": list(subject.subscriptions)},
        base_dir=_data_dir(),
    )
    if access.policy is None:
        await _send_policy_unavailable(
            send, headers, "Permission policy could not be read (see GET /permissions/status).")
        return _FENCE_ANSWERED
    return access.fenced


async def _handle_stock_levels(send, method: str, headers: dict[str, str]) -> None:
    """GET /api/stock -> Stage-7 get_stock_levels: the caller's on-hand stock,
    folded from stock_moves (object_stock.stock_levels). Owner-scoped -- the
    same fold the site_stock page uses, exposed as JSON for the MCP verb. A
    missing stock_moves collection or an anonymous caller returns an empty,
    non-error summary (nothing to fold), never a 500.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    subject = _permission_subject(headers)
    if not subject.user_id:
        await _send_json(send, {"status": "ok", "levels": [], "totals": [], "authenticated": False})
        return
    fence = await _route_fence(send, headers)
    if fence is _FENCE_ANSWERED:
        return
    try:
        levels = object_stock.stock_levels(base_dir=_data_dir(), owner=subject.user_id,
                                           fence=fence)
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        levels = {"levels": [], "totals": []}
    except (OSError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    await _send_json(send, {"status": "ok", **levels})


async def _handle_finance_summary(send, method: str, headers: dict[str, str]) -> None:
    """GET /api/finance/summary -> Stage-7 get_finance_summary: the caller's
    trial balance (per-account debit/credit totals over POSTED journals),
    folded by object_finance.trial_balance. Owner-scoped, same report the
    site_trial_balance page renders, as JSON for the MCP verb. No journals /
    anonymous -> empty rows, never a 500.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    subject = _permission_subject(headers)
    if not subject.user_id:
        await _send_json(send, {"status": "ok", "rows": [], "authenticated": False})
        return
    fence = await _route_fence(send, headers)
    if fence is _FENCE_ANSWERED:
        return
    try:
        rows = object_finance.trial_balance(base_dir=_data_dir(), owner=subject.user_id,
                                            fence=fence)
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        rows = []
    except (OSError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return
    await _send_json(send, {"status": "ok", "rows": rows})


async def _handle_feed(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    """GET /api/feed -> 64's composed, permission-gated follow-graph read.

    For the signed-in caller V: recent PUBLIC content authored by the
    accounts V follows, newest-first (plan/vocabulary/64-feed-spec.md).
    v1 is a pure filtered-read COMPOSITION -- two existing permission-gated
    /collections/{c}/records reads (58), riding V's own forwarded
    credentials through _internal_request -- never a direct read of the
    record layer. That is what guarantees the core privacy invariant: a
    followed account's PRIVATE content can never enter the feed, because
    every source read is subject to that collection's own row-filtered
    permission rule (e.g. articles' `public read where is_public=true`)
    exactly as if V had queried it directly. Following someone grants no
    additional read access -- it only adds an `owner_id IN (followed set)`
    predicate on top of the row filter that already applies.

    No 401 for an anonymous caller (unlike /api/activity above): the spec's
    Surfaces section says the feed is simply "not rendered" for anonymous
    visitors, and Degradation asks for an empty, non-error response in
    every degraded case (feed disabled, no viewer, no follows) -- so every
    early-return here is a 200 with an empty `items` list plus a flag
    saying why, never a 4xx/5xx.
    """
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    subject = _permission_subject(headers)
    viewer_id = subject.user_id
    if not viewer_id:
        await _send_json(
            send,
            {"status": "ok", "items": [], "count": 0, "authenticated": False},
        )
        return

    if not _feed_enabled():
        await _send_json(
            send,
            {"status": "ok", "items": [], "count": 0, "enabled": False},
        )
        return

    try:
        limit = _query_int(query, "limit", default=50, minimum=1, maximum=200)
        offset = _query_int(query, "offset", default=0, minimum=0)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    # Forward V's own credentials to every sub-read: a bearer/admin token
    # header if present, else the session cookie re-expressed as a bearer
    # token (_internal_request only carries an Authorization header, no
    # cookie jar) -- see _permission_identity for the same cookie-or-token
    # resolution order used to build `subject` above.
    authorization = headers.get("authorization") or ""
    if not authorization:
        cookie_token = _session_cookie_token(headers)
        if cookie_token:
            authorization = f"Bearer {cookie_token}"

    follows_query = urllib.parse.urlencode([("follower_id.eq", viewer_id), ("limit", "500")])
    follows_status, follows_payload = await _internal_request(
        "GET",
        "/collections/follows/records",
        follows_query,
        b"",
        authorization=authorization,
    )
    if await _send_if_unavailable(send, follows_status, follows_payload):
        return

    following_ids: list[str] = []
    if follows_status == 200 and isinstance(follows_payload, dict):
        for row in follows_payload.get("records") or []:
            following_id = row.get("following_id") if isinstance(row, dict) else None
            if following_id and following_id not in following_ids:
                following_ids.append(following_id)

    # 58's `in` cap (FILTER_IN_MAX_VALUES) directly bounds how many followed
    # accounts one feed read can scan. Over the cap: truncate to the first
    # N and say so, rather than silently dropping accounts or raising 58's
    # cap on this call site's behalf -- the spec's Storage section names
    # this exact cap-hit as the forcing function for the materialized
    # feed_items path, not something to paper over here.
    truncated_following = len(following_ids) > FILTER_IN_MAX_VALUES
    if truncated_following:
        following_ids = following_ids[:FILTER_IN_MAX_VALUES]

    response: dict[str, Any] = {"status": "ok", "authenticated": True}
    if truncated_following:
        response["truncated_following"] = True

    if not following_ids:
        response.update({"items": [], "count": 0})
        await _send_json(send, response)
        return

    items: list[dict[str, Any]] = []
    for source in _feed_sources():
        pairs = [(f"{source['owner_field']}.in", ",".join(following_ids))]
        if source["visibility_field"] and source["visibility_true_value"] is not None:
            pairs.append(
                (f"{source['visibility_field']}.eq", str(source["visibility_true_value"]))
            )
        pairs.append(("limit", "200"))
        source_status, source_payload = await _internal_request(
            "GET",
            f"/collections/{source['collection']}/records",
            urllib.parse.urlencode(pairs),
            b"",
            authorization=authorization,
        )
        if await _send_if_unavailable(send, source_status, source_payload):
            return
        if source_status != 200 or not isinstance(source_payload, dict):
            # One bad/missing/disallowed source degrades to fewer sources,
            # never an error -- same isolation 14's rollup definitions use
            # for "one bad definition is logged and skipped", applied here
            # to feed sources (spec's Degradation section).
            continue
        for record in source_payload.get("records") or []:
            if not isinstance(record, dict):
                continue
            items.append(
                {
                    "source_collection": source["collection"],
                    "source_id": record.get(source["link_field"]) or record.get("id"),
                    "author_id": record.get(source["owner_field"]),
                    "time": record.get(source["time_field"]) or "",
                    "summary": _feed_item_summary(record, source["summary_fields"]),
                    "record": record,
                }
            )

    # Step 3 of the spec's read shape: merge every source's already-small,
    # already-filtered rows by time_field, newest first -- no server sort
    # param exists for /collections/{c}/records (58's own Open Questions),
    # so this handler does the k-way merge itself.
    items.sort(key=lambda item: item["time"], reverse=True)
    total = len(items)
    window = items[offset : offset + limit]
    response.update({"items": window, "count": len(window), "total": total})
    await _send_json(send, response)


async def _send_if_unavailable(send, status: int, payload: Any) -> bool:
    """Pass a sub-read's 503 through (policy or identity store unavailable).

    The feed degrades a refused or missing source to "fewer items", but a 503
    is not a refusal: it means the box cannot decide right now, and an empty
    200 would tell the caller there is nothing new. Its body carries no parse
    error for a non-admin caller (the sub-read already decided that).
    """
    if status != 503:
        return False
    body = payload if isinstance(payload, dict) else {"status": "error", "error": str(payload)}
    headers = None
    retry_after = body.get("retry_after")
    if retry_after is not None:
        headers = [("retry-after", str(retry_after))]
    await _send_json(send, body, status=503, headers=headers)
    return True


def _feed_enabled() -> bool:
    value = os.environ.get(FEED_ENABLED_ENV)
    if value is None:
        return True
    return value.strip().lower() in TRUE_VALUES


def _feed_sources() -> list[dict[str, Any]]:
    """Discover feed-source collections via schema metadata (64's `blocks.feed`).

    A collection opts into the feed by declaring `blocks.feed` in its
    schema (plan/vocabulary/64-feed-spec.md's Parameterization section) --
    additive-opt-in, same posture as every other block key in this
    vocabulary; nothing is swept in by default.

    `blocks` is a first-class schema metadata key (whitelisted in
    object_schemas._normalize_schema alongside `flow`/`views`), so it
    survives normalization and install and is read through the ordinary,
    cached get_schema path -- never a raw side-channel file read.
    """
    sources: list[dict[str, Any]] = []
    try:
        summaries = object_schemas.list_schemas(base_dir=_data_dir())
    except (OSError, ValueError):
        return sources

    for summary in summaries:
        if summary.get("source") != "manual":
            continue  # blocks.feed can only be declared in a manual schema
        name = summary.get("name")
        if not name or not object_schemas.validate_schema_name(name):
            continue
        try:
            raw = object_schemas.get_schema(name, base_dir=_data_dir())
        except (object_schemas.SchemaNotFoundError, OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue

        blocks = raw.get("blocks")
        feed_block = blocks.get("feed") if isinstance(blocks, dict) else None
        if not isinstance(feed_block, dict):
            continue

        owner_field = feed_block.get("owner_field")
        time_field = feed_block.get("time_field")
        if not isinstance(owner_field, str) or not owner_field:
            continue
        if not isinstance(time_field, str) or not time_field:
            continue

        summary_fields = feed_block.get("summary_fields")
        if not isinstance(summary_fields, list) or not summary_fields:
            views = raw.get("views")
            summary_fields = views.get("list_fields") if isinstance(views, dict) else None
        if not isinstance(summary_fields, list):
            summary_fields = []
        summary_fields = [field for field in summary_fields if isinstance(field, str)]

        link_field = feed_block.get("link_field")
        if not isinstance(link_field, str) or not link_field:
            link_field = "id"

        visibility_field = feed_block.get("visibility_field")
        if not isinstance(visibility_field, str) or not visibility_field:
            visibility_field = None

        sources.append(
            {
                "collection": name,
                "owner_field": owner_field,
                "visibility_field": visibility_field,
                "visibility_true_value": feed_block.get("visibility_true_value"),
                "time_field": time_field,
                "summary_fields": summary_fields,
                "link_field": link_field,
            }
        )
    return sources


def _feed_item_summary(record: dict[str, Any], summary_fields: list[str]) -> str:
    parts = [str(record[field]).strip() for field in summary_fields if record.get(field)]
    return " — ".join(part for part in parts if part)


async def _handle_schema(
    send,
    method: str,
    schema: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> None:
    if method != "GET":
        if method == "PUT":
            await _handle_schema_put(send, schema, body, headers)
            return
        if method == "POST":
            await _handle_schema_post(send, schema, body, headers)
            return
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    if query.get("versions") == "true":
        await _handle_schema_versions_get(send, schema, query, headers)
        return

    if "version" in query:
        await _handle_schema_version_get(send, schema, query, headers)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Schema detail requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        schema_payload = object_schemas.get_schema(schema, base_dir=_data_dir())
    except object_schemas.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_schemas.SchemaNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "schema": schema_payload,
        },
    )


async def _handle_schema_put(
    send,
    schema: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error_with_reason(
        headers,
        f"Schema writes require {ADMIN_TOKEN_ENV}.",
        "Schema writes",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        payload = _parse_json_body(body)
        schema_payload = _schema_payload_from_request(payload)
        normalized_schema = object_schemas.normalize_schema(schema, schema_payload, source="manual")
        author = _payload_text(payload, "author", "api")
        message = _payload_text(payload, "message", "Updated schema via API")
        version_id = _schema_version_manager().save_version(
            schema=schema,
            content=object_schema_versions.schema_version_content(normalized_schema),
            author=author,
            message=message,
        )
        saved_schema = object_schemas.replace_schema(
            schema,
            normalized_schema,
            base_dir=_data_dir(),
        )
    except object_schemas.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_schema_versions.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "message": (
                f"Schema saved as history entry {version_id}; "
                f"the schema's own version field is {saved_schema.get('version')}"
            ),
            "version_id": version_id,
            "collection": schema,
            "schema": saved_schema,
            # Saved as written; these only say what looks like a mistake
            # (object_schemas.schema_warnings). Nothing was refused.
            "warnings": object_permission_store.schema_warnings(saved_schema, _data_dir()),
        },
    )


async def _handle_schema_post(
    send,
    schema: str,
    body: bytes,
    headers: dict[str, str],
) -> None:
    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    if payload.get("action") != "rollback":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    await _handle_schema_rollback_post(send, schema, payload, headers)


async def _handle_schema_versions_get(
    send,
    schema: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(
        headers,
        f"Schema versions require {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        object_schemas.get_schema(schema, base_dir=_data_dir())
        limit = _query_int(query, "limit", default=10, minimum=1, maximum=100)
        versions = _schema_version_manager().get_history(schema, limit=limit)
    except object_schemas.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_schemas.SchemaNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except object_schema_versions.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "collection": schema,
            "versions": versions,
            "count": len(versions),
        },
    )


async def _handle_schema_version_get(
    send,
    schema: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(
        headers,
        f"Schema version detail requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        version_id = _query_int(query, "version", minimum=1)
        version = _schema_version_manager().get_version(schema, version_id)
    except object_schema_versions.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    if version is None:
        await _send_json(
            send,
            {"status": "error", "error": f"Version {version_id} not found for schema {schema}"},
            status=404,
        )
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "collection": schema,
            "version": _schema_version_payload(version),
        },
    )


async def _handle_schema_rollback_post(
    send,
    schema: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> None:
    gate_error = _admin_token_gate_error(
        headers,
        f"Schema rollback requires {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        version_id = _payload_int(payload, "version_id", minimum=1)
        author = _payload_text(payload, "author", "api")
        message = _payload_text(payload, "message", f"Rollback schema to version {version_id}")
        new_version_id = _schema_version_manager().rollback(
            schema=schema,
            to_version=version_id,
            author=author,
            message=message,
        )
        new_version = _schema_version_manager().get_version(schema, new_version_id)
        if new_version is None:
            raise object_schema_versions.SchemaVersionNotFoundError(
                f"Version {new_version_id} not found for schema {schema}"
            )
        schema_payload = json.loads(new_version["content"])
        saved_schema = object_schemas.replace_schema(schema, schema_payload, base_dir=_data_dir())
    except object_schemas.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_schema_versions.InvalidSchemaNameError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except object_schema_versions.SchemaVersionNotFoundError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=404)
        return
    except (json.JSONDecodeError, ValueError) as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    await _send_json(
        send,
        {
            "status": "ok",
            "message": f"Rolled back schema to version {version_id}",
            "version_id": version_id,
            "new_version_id": new_version_id,
            "collection": schema,
            "schema": saved_schema,
        },
    )


def _object_source_payload(source) -> dict[str, str]:
    return {
        "object_id": source.object_id,
        "path": source.relative_path.as_posix(),
        "owner": _object_owner(source.object_id),
    }


def _schema_version_payload(version: dict[str, Any]) -> dict[str, Any]:
    payload = dict(version)
    content = payload.get("content")
    if isinstance(content, str):
        try:
            payload["schema"] = json.loads(content)
        except json.JSONDecodeError:
            pass
    return payload


def _object_owner(object_id: str) -> str:
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return "system"
    user_id, _ = parsed
    return str(user_id)


def _object_collection(object_id: str) -> str | None:
    parsed = parse_user_object_id(object_id)
    if parsed is not None:
        _, name = parsed
        return name.split("_", 1)[0] if name else None

    return object_id.split("_", 1)[0] if object_id else None


def _append_execution_log(result: object_execution.ObjectExecutionResult) -> None:
    if result.path is None:
        return

    try:
        if result.ok:
            object_logs.append_object_log(
                result.object_id,
                "DEBUG",
                f"{result.method} completed successfully",
                base_dir=_data_dir(),
                correlation_id=result.correlation_id,
                method=result.method,
                status="success",
                duration_ms=result.duration_ms,
            )
            return

        error_type = result.error.type if result.error is not None else None
        error = result.error.message if result.error is not None else None
        object_logs.append_object_log(
            result.object_id,
            "ERROR",
            f"{result.method} failed: {error}",
            base_dir=_data_dir(),
            correlation_id=result.correlation_id,
            method=result.method,
            status="error",
            duration_ms=result.duration_ms,
            error_type=error_type,
            error=error,
        )
    except Exception:
        # Logging is feedback for the dev loop; it should not change the object response.
        pass


def _append_file_log(
    object_id: str,
    *,
    operation: str,
    metadata: Mapping[str, Any],
    method: str,
) -> None:
    try:
        object_logs.append_object_log(
            object_id,
            "INFO",
            f"File {operation}: {metadata['name']}",
            base_dir=_data_dir(),
            method=method,
            status="success",
            file_name=metadata.get("name"),
            file_size=metadata.get("size"),
            file_operation=operation,
        )
    except Exception:
        # File logs are operator feedback; file writes should not fail because logging failed.
        pass


def _append_file_change_log(
    object_id: str,
    *,
    operation: str,
    metadata: Mapping[str, Any],
    method: str,
    actor: str,
    correlation_id: str | None,
) -> dict[str, Any] | None:
    action = {
        "created": "file_create",
        "updated": "file_update",
        "deleted": "file_delete",
    }.get(operation)
    if action is None:
        return None

    try:
        return object_file_changes.append_file_change(
            object_id=object_id,
            action=action,
            file_name=str(metadata.get("name") or ""),
            file_size=int(metadata["size"]) if "size" in metadata else None,
            actor=actor,
            message=f"File {operation}: {metadata.get('name')}",
            correlation_id=correlation_id,
            details={
                "method": method,
                "modified": metadata.get("modified"),
            },
            base_dir=_data_dir(),
        )
    except Exception:
        # File-change entries are operator feedback; file writes already succeeded.
        return None


def _append_source_change_log(
    object_id: str,
    *,
    action: str,
    version_id: int,
    from_version_id: int | None = None,
    actor: str = "api",
    message: str = "",
    correlation_id: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> None:
    fields: dict[str, Any] = {
        "action": action,
        "version_id": version_id,
    }
    if from_version_id is not None:
        fields["from_version_id"] = from_version_id

    try:
        object_source_changes.append_source_change(
            object_id=object_id,
            action=action,
            version_id=version_id,
            from_version_id=from_version_id,
            actor=actor,
            message=message,
            correlation_id=correlation_id,
            details=details,
            base_dir=_data_dir(),
        )
        object_logs.append_object_log(
            object_id,
            "INFO",
            f"{action} version {version_id}",
            base_dir=_data_dir(),
            correlation_id=correlation_id or object_correlation.current_correlation_id(),
            **fields,
        )
    except Exception:
        # Source-change entries are operator feedback; source writes already succeeded.
        pass


def _object_count() -> int:
    return sum(1 for _ in iter_object_sources())


def _pyproject_version(path: Path | None = None) -> str | None:
    """The `version = "..."` line of the [project] table of the pyproject.toml
    beside this file, or None (missing, unreadable, not TOML, or no non-empty
    string version)."""
    import tomllib

    path = path or Path(__file__).resolve().parent / "pyproject.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    project = data.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    return version if isinstance(version, str) and version else None


def _package_version() -> str:
    # Installed metadata wins. The Docker image runs from the source tree
    # without installing it, so then the pyproject.toml beside this file says.
    try:
        return importlib_metadata.version("dbbasic-object-server")
    except importlib_metadata.PackageNotFoundError:
        return _pyproject_version() or "0.0.1"


BUILD_COMMIT_ENV = "DBBASIC_BUILD_COMMIT"
BUILD_COMMIT_FILE = Path(__file__).resolve().parent / "BUILD_COMMIT"
_BUILD_COMMIT_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _build_commit() -> str | None:
    """The git commit this build came from (lowercase hex), or None when unknown.

    DBBASIC_BUILD_COMMIT wins; else the BUILD_COMMIT file the Docker build
    writes beside this module; else None. Never runs git: a `git archive`
    tree has no .git. Only 7 to 40 hex characters count, so a bad value can
    never put other text in the startup line or in JSON.
    """
    raw = os.environ.get(BUILD_COMMIT_ENV)
    if raw is None or not raw.strip():
        try:
            raw = BUILD_COMMIT_FILE.read_text(encoding="utf-8", errors="replace")[:200]
        except OSError:
            return None
    raw = raw.strip()
    if _BUILD_COMMIT_RE.fullmatch(raw):
        return raw.lower()
    return None


def _station_id() -> str:
    return os.environ.get("DBBASIC_STATION_ID") or os.environ.get("STATION_ID") or "standalone"


def _rate_limit_identity(scope: dict[str, Any], headers: dict[str, str]) -> str:
    token = _authorization_token(headers)
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if token and admin_token and _secret_equals(token, admin_token):
        return f"token:{_hash_identity(token)}"

    return f"ip:{_client_ip(scope, headers)}"


def _hash_identity(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


_REQUEST_CLIENT_IP: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dbbasic_request_client_ip", default=None)
# (token, device name) from the request's entry check (_device_token_entry_check).
# Every later identity lookup in the same request reuses it: one store read
# per request, and a token revoked mid-request cannot flip the request to a
# 401 halfway through or count a failure against the device.
_REQUEST_DEVICE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "dbbasic_request_device", default=None)
# The replication key this request was let in with (_replication_key_entry_check):
# set only for a good key on a /replication/ route. The route reads its scope
# from here and never looks the key up again.
_REQUEST_REPLICATION_KEY: contextvars.ContextVar[
    object_replication_keys.ReplicationKeyCheck | None
] = contextvars.ContextVar("dbbasic_request_replication_key", default=None)


def _trusted_proxy_hops() -> int:
    try:
        hops = int(os.environ.get(TRUSTED_PROXY_HOPS_ENV, "1"))
    except ValueError:
        return 1
    return max(1, min(hops, 10))


def _valid_ip(text: str) -> str | None:
    """The address in a proxy header value, or None. Some proxies write a
    port (`1.2.3.4:5678`, `[2001:db8::1]:443`); refusing those would put
    every client in the proxy's one rate-limit bucket."""
    text = text.strip()
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:
        text = text.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _client_ip(scope: dict[str, Any], headers: dict[str, str]) -> str:
    """The caller's address, for rate limits, signup and objects.

    Proxy headers count only when DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS is
    on. Each trusted proxy appends the address it saw to X-Forwarded-For,
    so the client's address is the entry DBBASIC_TRUSTED_PROXY_HOPS from
    the right. Anything further left was written by the client and can say
    anything; the leftmost entry used to be taken, which let a client
    behind an appending proxy pick its own address. With fewer entries than
    hops, the socket peer is used. A value that is not an IP address is
    ignored.
    """
    if _env_enabled(RATE_LIMIT_TRUST_PROXY_HEADERS_ENV):
        forwarded = [part.strip() for part in headers.get("x-forwarded-for", "").split(",")]
        forwarded = [part for part in forwarded if part]
        if forwarded:
            hops = _trusted_proxy_hops()
            if len(forwarded) >= hops:
                chosen = _valid_ip(forwarded[-hops])
                if chosen:
                    return chosen
            else:
                # Fewer entries than trusted proxies: every entry present
                # may be client-written, so none is believed. The socket
                # peer is the only address nobody else wrote.
                client = scope.get("client")
                if isinstance(client, (list, tuple)) and client:
                    return str(client[0])
                return "127.0.0.1"

        real_ip = _valid_ip(headers.get("x-real-ip", ""))
        if real_ip:
            return real_ip

    client = scope.get("client")
    if isinstance(client, (list, tuple)) and client:
        return str(client[0])

    return "127.0.0.1"


def _storage_check() -> dict[str, str]:
    check_path = os.path.join(_data_dir(), ".health_check")
    try:
        os.makedirs(_data_dir(), exist_ok=True)
        with open(check_path, "w", encoding="utf-8") as handle:
            handle.write("ok")
        with open(check_path, encoding="utf-8") as handle:
            handle.read()
        os.unlink(check_path)
    except OSError as exc:
        return {
            "status": "error",
            "message": str(exc),
        }

    return {"status": "ok"}


async def _handle_admin_ops(
    send,
    method: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(
        headers,
        f"Ops events require {ADMIN_TOKEN_ENV}.",
    )
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        events = object_ops_log.read_events(
            base_dir=_data_dir(),
            limit=_query_int(query, "limit", default=100, minimum=1, maximum=1000),
            kind=_optional_query_text(query, "kind"),
            event=_optional_query_text(query, "event"),
            identifier=_optional_query_text(query, "identifier"),
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    payload: dict[str, Any] = {"status": "ok", "events": events, "count": len(events)}
    fs_warning = object_data_dir_fs.last_warning()
    if fs_warning is not None:
        # Only when there is something to say: the answer is otherwise unchanged.
        payload["data_dir_filesystem"] = {"path": fs_warning.path, "type": fs_warning.fs_type,
                                          "warning": fs_warning.message}
    replication_warnings = _replication_settings_warnings()
    if replication_warnings:
        # A collection named in DBBASIC_REPLICATION_COLLECTIONS that does not
        # exist: derived on each request, so it goes once the collection does.
        payload["replication"] = {"warnings": replication_warnings}
    if object_replication_journal.enabled() and object_replication.configured():
        # A follower's panel: where it is against its primary, and why it
        # stopped if it did. Only on a follower (and behind this route's
        # admin gate): elsewhere the answer is what it always was.
        payload["replication"] = {**_replication_admin_status(),
                                  **payload.get("replication", {})}
    await _send_json(send, payload)


def _replication_admin_status() -> dict[str, Any]:
    """object_replication.admin_status for this box; never raises (a status
    page that fails would hide what it exists to show)."""
    try:
        return object_replication.admin_status(_data_dir())
    except Exception as exc:  # noqa: BLE001
        return {"error": f"replication status could not be read ({type(exc).__name__})"}


async def _handle_admin_replication(send, method: str, headers: dict[str, str]) -> None:
    """GET /admin/replication: this box's replication role and, on a
    follower, its lag, last good pull, state and divergence. Admin only, as
    every /admin route: the divergence names a record and its revs. Routed
    only with replication on."""
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    gate_error = _admin_token_gate_error(headers, f"Replication status requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return
    answer = await asyncio.to_thread(_replication_admin_status)
    await _send_json(send, {"status": "ok", "replication": answer})


# POST /admin/replication/{promote,fence,rejoin}: a person's acts on this box
# (object_replication.promote, fence, rejoin; the same as `python -m
# object_replication <act>` for a box whose server is down).
_REPLICATION_ACTS = {
    http_api_contract.ADMIN_REPLICATION_PROMOTE_PATH: "promote",
    http_api_contract.ADMIN_REPLICATION_FENCE_PATH: "fence",
    http_api_contract.ADMIN_REPLICATION_REJOIN_PATH: "rejoin",
}


def _replication_act(act: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base_dir = _data_dir()
    allowed = {"promote": {"expected_epoch", "primary_is_stopped", "force"},
               "fence": {"epoch", "primary", "started_after_seq", "chain", "floors"},
               "rejoin": {"primary", "force"}}[act]
    unknown = sorted(set(payload) - allowed)
    if unknown:
        return 400, {"status": "error", "error": f"Unknown field(s): {', '.join(unknown)}"}
    force = payload.get("force", False)
    if not isinstance(force, bool):
        return 400, {"status": "error", "error": "Field 'force' must be true or false"}
    try:
        if act == "promote":
            result = object_replication.promote(
                base_dir, expected_epoch=payload.get("expected_epoch"),
                primary_is_stopped=payload.get("primary_is_stopped"), force=force)
            return 200, {"status": "ok", **result}
        if act == "fence":
            result = object_replication.fence(
                base_dir, epoch=payload.get("epoch"), primary=payload.get("primary"),
                started_after_seq=payload.get("started_after_seq"), chain=payload.get("chain"),
                floors=payload.get("floors"))
            return 200, {"status": "ok", **result}
        result = object_replication.rejoin(base_dir, payload.get("primary"), force=force)
        return 202, {"status": "ok", **result}
    except object_replication.PromotionRefused as exc:
        return 409, {"status": "error", "error": str(exc), "code": exc.code}
    except ValueError as exc:
        return 400, {"status": "error", "error": str(exc)}
    except object_replication_journal.ReplicationError as exc:
        return 409, {"status": "error", "error": str(exc), "code": "replication_state"}


async def _handle_admin_replication_act(send, method: str, path: str, body: bytes,
                                        headers: dict[str, str]) -> None:
    """Promote this follower, fence this old primary, or rejoin it as a
    follower of the new primary. POST only; the admin gate; a request that
    names another origin (Origin or Referer) is refused whatever credential
    it carries, as these change who takes writes. Routed only with
    replication on."""
    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405,
                         headers=[("allow", "POST")])
        return
    if not _cookie_request_origin_allowed(headers):
        await _send_json(send, {"status": "error", "error": "Cross-origin request rejected"},
                         status=403)
        return
    act = _REPLICATION_ACTS[path]
    gate_error = _admin_token_gate_error(headers, f"Replication {act} requires {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return
    try:
        payload = _parse_json_body(body)
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    if not isinstance(payload, dict):
        await _send_json(send, {"status": "error", "error": "Request body must be a JSON object"},
                         status=400)
        return
    status, answer = await asyncio.to_thread(_replication_act, act, payload)
    await _send_json(send, answer, status=status, headers=[("cache-control", "no-store")])


BACKUP_SCHEDULE_ENV = "DBBASIC_BACKUP_SCHEDULE"


def _backup_schedule_payload() -> dict[str, Any]:
    """Automatic backups are a config option; report whether one is set.

    Scheduled runs are driven by an external timer (systemd/cron) calling
    `object_backup.py create`; DBBASIC_BACKUP_SCHEDULE records the operator's
    intent so clients can show it. On-demand create/download always work.
    """
    schedule = os.environ.get(BACKUP_SCHEDULE_ENV, "").strip()
    return {"scheduled": bool(schedule), "schedule": schedule or None, "env": BACKUP_SCHEDULE_ENV,
            # The daemon's own scheduled backups (object_backup_schedule),
            # reported in full under /admin/status "scheduled_backups".
            "destination_configured": object_backup_schedule.config()["enabled"],
            "destination_env": object_backup_schedule.DESTINATION_ENV}


def _scheduled_backups_payload() -> dict[str, Any]:
    """object_backup_schedule.status for this box, never raising: a status
    page that fails because the backup status could not be read would hide
    exactly the thing it exists to show, so an unreadable status is itself
    reported as a problem."""
    try:
        return object_backup_schedule.status(_data_dir())
    except Exception as exc:  # noqa: BLE001
        return {"enabled": object_backup_schedule.config()["enabled"], "healthy": False,
                "problems": [{"id": "status_unreadable",
                              "message": f"backup status could not be read: {exc}"}],
                "warnings": []}


def _scheduled_backup_alert(payload: Mapping[str, Any]) -> str | None:
    problems = payload.get("problems") or []
    if not problems:
        return None
    return "BACKUPS NEED ATTENTION: " + "; ".join(str(p.get("message")) for p in problems)


async def _handle_admin_scheduled_backups(
    send,
    method: str,
    path: str,
    headers: dict[str, str],
) -> None:
    """Scheduled backups: GET the status; POST .../run to back up now, POST
    .../test to restore-test the newest snapshot now. Admin only.

    A POST starts the work on a thread and answers 202 at once: a large box
    takes minutes, longer than a proxy waits, and the result belongs in the
    status (GET this route, /admin/status) where every other surface reads
    it, not in one HTTP response somebody may never see. 409 when backups
    are off or a run is already going.
    """
    gate_error = _admin_token_gate_error(headers, f"Backups require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if path == http_api_contract.ADMIN_SCHEDULED_BACKUPS_PATH:
        if method != "GET":
            await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
            return
        await _send_json(send, {"status": "ok", "scheduled_backups": _scheduled_backups_payload()})
        return

    if method != "POST":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    if not object_backup_schedule.config()["enabled"]:
        await _send_json(send, {
            "status": "error",
            "error": f"Scheduled backups are off; set {object_backup_schedule.DESTINATION_ENV} "
                     "to a directory outside the data directory (a mounted disk, NFS, or a "
                     "folder another tool syncs away)."}, status=409)
        return
    kind = "backup" if path == http_api_contract.ADMIN_SCHEDULED_BACKUPS_RUN_PATH else "restore_test"
    if kind == "restore_test" and not object_backup_schedule.list_snapshots(
            object_backup_schedule.config()["destination"]):
        await _send_json(send, {"status": "error",
                                "error": "There is no snapshot at the destination to test."},
                         status=409)
        return
    thread = object_backup_schedule.start_in_background(kind, _data_dir())
    if thread is None:
        await _send_json(send, {"status": "error",
                                "error": "A backup or restore test is already running."},
                         status=409)
        return
    _append_ops_auth_event(event=f"scheduled_{kind}_started",
                           identifier=_record_change_actor(headers))
    await _send_json(send, {"status": "ok", "started": kind,
                            "scheduled_backups": _scheduled_backups_payload()}, status=202)


async def _handle_admin_backups(
    send,
    method: str,
    headers: dict[str, str],
) -> None:
    """List runtime backups (GET) or create one on demand (POST). Admin only."""
    gate_error = _admin_token_gate_error(headers, f"Backups require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    if method == "GET":
        try:
            backups = object_backup_index.list_backups(data_dir=_data_dir())
        except (OSError, ValueError) as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return
        await _send_json(
            send,
            {
                "status": "ok",
                "backups": backups,
                "count": len(backups),
                "schedule": _backup_schedule_payload(),
            },
        )
        return

    if method == "POST":
        try:
            backup = object_backup_index.create_backup(data_dir=_data_dir())
        except object_backup.BackupError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
            return
        except OSError as exc:
            await _send_json(
                send, {"status": "error", "error": f"Could not create backup: {exc}"}, status=500
            )
            return
        _append_ops_auth_event(event="backup_created", identifier=_record_change_actor(headers),
                               label=str(backup.get("id")))
        await _send_json(send, {"status": "ok", "backup": backup}, status=201)
        return

    await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)


async def _handle_admin_backup_download(
    send,
    method: str,
    backup_id: str,
    headers: dict[str, str],
) -> None:
    """Stream one backup archive. Admin only — it contains all runtime data."""
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(headers, f"Backups require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        path = object_backup_index.backup_path(backup_id, data_dir=_data_dir())
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    if not path.is_file():
        await _send_json(send, {"status": "error", "error": "Backup not found"}, status=404)
        return

    try:
        content = path.read_bytes()
    except OSError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=500)
        return

    _append_ops_auth_event(event="backup_downloaded", identifier=_record_change_actor(headers),
                           label=backup_id)
    await _send_bytes(
        send,
        content,
        content_type="application/gzip",
        extra_headers=[
            (b"content-disposition", f'attachment; filename="{backup_id}"'.encode("latin-1", "replace")),
            (b"x-content-type-options", b"nosniff"),
        ],
    )


async def _handle_admin_backup_preview(
    send,
    method: str,
    backup_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Preview what restoring part of a backup would change. Read-only, admin only."""
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(headers, f"Backups require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        path = object_backup_index.backup_path(backup_id, data_dir=_data_dir())
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    if not path.is_file():
        await _send_json(send, {"status": "error", "error": "Backup not found"}, status=404)
        return

    kind = _optional_query_text(query, "kind")
    if kind != "collection":
        await _send_json(
            send, {"status": "error", "error": "unsupported preview kind"}, status=400
        )
        return

    name = _optional_query_text(query, "name")
    if not name:
        await _send_json(
            send, {"status": "error", "error": "Query parameter 'name' is required"}, status=400
        )
        return

    try:
        preview = object_backup_index.preview_collection(backup_id, name, data_dir=_data_dir())
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", "preview": preview})


async def _handle_admin_backup_record(
    send,
    method: str,
    backup_id: str,
    query: dict[str, str],
    headers: dict[str, str],
) -> None:
    """Pull one record's backup-vs-live status, without restoring. Admin only."""
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return

    gate_error = _admin_token_gate_error(headers, f"Backups require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return

    try:
        path = object_backup_index.backup_path(backup_id, data_dir=_data_dir())
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    if not path.is_file():
        await _send_json(send, {"status": "error", "error": "Backup not found"}, status=404)
        return

    collection = _optional_query_text(query, "collection")
    if not collection:
        await _send_json(
            send,
            {"status": "error", "error": "Query parameter 'collection' is required"},
            status=400,
        )
        return

    record_id = _optional_query_text(query, "id")
    if not record_id:
        await _send_json(
            send, {"status": "error", "error": "Query parameter 'id' is required"}, status=400
        )
        return

    try:
        record = object_backup_index.preview_record(
            backup_id, collection, record_id, data_dir=_data_dir()
        )
    except ValueError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return

    await _send_json(send, {"status": "ok", "record": record})


def _append_ops_execution_error(
    object_id: str,
    method: str,
    result: object_execution.ObjectExecutionResult,
    headers: dict[str, str],
) -> None:
    try:
        subject = _permission_subject(headers)
        object_ops_log.append_event(
            object_ops_log.EXECUTION_ERROR,
            {
                "object_id": object_id,
                "method": method,
                "error_type": result.error.type if result.error is not None else None,
                "message": (result.error.message if result.error is not None else "")[:500],
                "user_id": subject.user_id,
                "correlation_id": object_correlation.current_correlation_id(),
            },
            base_dir=_data_dir(),
        )
    except (OSError, ValueError):
        pass


def _login_lockout_attempts() -> int:
    value = os.environ.get(LOGIN_LOCKOUT_ATTEMPTS_ENV, "")
    try:
        return int(value) if value.strip() else DEFAULT_LOGIN_LOCKOUT_ATTEMPTS
    except ValueError:
        return DEFAULT_LOGIN_LOCKOUT_ATTEMPTS


def _login_lockout_window_seconds() -> int:
    value = os.environ.get(LOGIN_LOCKOUT_WINDOW_SECONDS_ENV, "")
    try:
        return int(value) if value.strip() else DEFAULT_LOGIN_LOCKOUT_WINDOW_SECONDS
    except ValueError:
        return DEFAULT_LOGIN_LOCKOUT_WINDOW_SECONDS


def _login_locked(identifier: str) -> bool:
    """Return whether recent failures lock this identifier out of login.

    Counts `login_failed` ops events for the identifier that are newer than
    the lockout window and newer than the identifier's last successful login.
    Locked attempts are recorded as `login_locked`, so an attacker cannot
    extend the lockout window by hammering a locked identifier.
    """
    attempts = _login_lockout_attempts()
    identifier = _lockout_identifier(identifier)
    if attempts <= 0 or not identifier:
        return False

    window = _login_lockout_window_seconds()
    cutoff = datetime.now(timezone.utc).timestamp() - window
    try:
        events = object_ops_log.read_events(
            base_dir=_data_dir(),
            kind=object_ops_log.AUTH,
            identifier=identifier,
            limit=max(attempts * 3, 20),
        )
    except (OSError, ValueError) as exc:
        # Fail open, by the owner's decision: a broken ops log must not stop everyone signing in. But never
        # quietly: the operator is told, at most every few minutes, and /admin/status carries an alert.
        _login_lockout_unreadable(exc)
        return False
    _login_lockout_readable()

    failures = 0
    for entry in events:
        try:
            timestamp = datetime.fromisoformat(
                str(entry.get("timestamp", "")).replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            continue
        if timestamp < cutoff:
            break
        event = entry.get("event")
        if event in ("login_succeeded", "password_reset"):
            break
        if event == "login_failed":
            failures += 1
            if failures >= attempts:
                return True
    return False


LOGIN_LOCKOUT_ALERT_SECONDS = 300.0
_LOGIN_LOCKOUT_ALERT_LOCK = threading.Lock()
# data dir -> what went wrong reading the ops log for the lockout, since the last good read
_LOGIN_LOCKOUT_ALERT_STATE: dict[str, dict[str, Any]] = {}


def _login_lockout_unreadable(exc: BaseException, now: float | None = None) -> None:
    """Record that the lockout could not read the ops log, and warn, at most once per LOGIN_LOCKOUT_ALERT_SECONDS.

    The warning goes to the server log (ERROR, and stderr) and to the object
    log of object_server (GET /admin/logs); /admin/status shows an alert until
    a read works again. Never raises: this runs inside sign-in."""
    now = time.monotonic() if now is None else now
    key = str(_data_dir())
    error = f"{exc.__class__.__name__}: {exc}"[:300]
    with _LOGIN_LOCKOUT_ALERT_LOCK:
        state = _LOGIN_LOCKOUT_ALERT_STATE.get(key)
        if state is None:
            state = _LOGIN_LOCKOUT_ALERT_STATE[key] = {
                "since": _utc_timestamp(), "failures": 0, "unwarned": 0, "warned_at": None,
            }
            state["unwarned_since"] = state["since"]
        state["failures"] += 1
        state["unwarned"] += 1
        state["last_error"] = error
        state["last_at"] = _utc_timestamp()
        if state["warned_at"] is not None and now - state["warned_at"] < LOGIN_LOCKOUT_ALERT_SECONDS:
            return
        state["warned_at"] = now
        count, state["unwarned"] = state["unwarned"], 0
        counted_since, state["unwarned_since"] = state["unwarned_since"], _utc_timestamp()
    message = (
        "Sign-in lockout is not working: the ops log it counts failed attempts in could not be read "
        f"({error}); {count} sign-in attempt(s) since {counted_since} were let through without the count. "
        "Sign-in still works. Fix the ops log (data/ops) to bring the lockout back."
    )
    try:
        _LOG.error(message)
        print(f"[dbbasic] ERROR: {message}", file=sys.stderr)
        object_logs.append_object_log("object_server", "ERROR", message, base_dir=_data_dir())
    except Exception:  # noqa: BLE001 -- a warning must not take sign-in down
        pass


def _login_lockout_readable() -> None:
    """The ops log read again: end the alert, and say so once."""
    key = str(_data_dir())
    with _LOGIN_LOCKOUT_ALERT_LOCK:
        state = _LOGIN_LOCKOUT_ALERT_STATE.pop(key, None)
    if state is not None:
        try:
            _LOG.info("Sign-in lockout is working again (the ops log could be read)")
            print("[dbbasic] sign-in lockout is working again", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass


def _login_lockout_alert() -> str | None:
    """The /admin/status alert while the lockout cannot read the ops log, or None."""
    with _LOGIN_LOCKOUT_ALERT_LOCK:
        state = dict(_LOGIN_LOCKOUT_ALERT_STATE.get(str(_data_dir())) or {})
    if not state:
        return None
    return (
        "Sign-in lockout is not working: the ops log could not be read when counting failed sign-in attempts "
        f"({state['last_error']}), {state['failures']} time(s) since {state['since']}, last at {state['last_at']}. "
        "Sign-in is allowed without the count, so there is no per-address limit on password guesses until the "
        "ops log (data/ops) can be read again."
    )


# The auth events _login_locked reads. Their identifier is recorded the way sign-in matches it (spaces
# trimmed, case folded): counted per spelling, "Ann@x.org", "ANN@x.org" and " ann@x.org" each bought a
# fresh run of tries against the one account, and a reset logged under the stored spelling cleared nothing.
_LOCKOUT_EVENTS = frozenset({"login_failed", "login_locked", "login_succeeded", "password_reset"})


def _lockout_identifier(identifier: Any) -> str:
    # NFKC as well as case: sign-in also finds a user by a lookalike form of the address (fullwidth
    # letters, ligatures), and each such form must not buy its own run of tries
    return object_identity.email_key(identifier)


def _append_ops_auth_event(
    event: str,
    *,
    identifier: str | None = None,
    user_id: str | None = None,
    method: str | None = None,
    label: str | None = None,
) -> None:
    if event in _LOCKOUT_EVENTS and identifier:
        identifier = _lockout_identifier(identifier)
    try:
        object_ops_log.append_event(
            object_ops_log.AUTH,
            {
                "event": event,
                "identifier": identifier,
                "user_id": user_id,
                "auth_method": method,
                "label": label,
                "correlation_id": object_correlation.current_correlation_id(),
            },
            base_dir=_data_dir(),
        )
    except (OSError, ValueError):
        pass


_METRICS_SNAPSHOT_LOCK = threading.Lock()
_LAST_METRICS_SNAPSHOT = 0.0


def _maybe_append_metrics_snapshot() -> None:
    """Persist one metrics history row per interval while traffic flows."""
    global _LAST_METRICS_SNAPSHOT
    interval = _metrics_snapshot_seconds()
    if interval <= 0:
        return

    now = time.time()
    with _METRICS_SNAPSHOT_LOCK:
        if now - _LAST_METRICS_SNAPSHOT < interval:
            return
        _LAST_METRICS_SNAPSHOT = now

    try:
        metrics = _metrics.snapshot()
        system = _system_snapshot()
        object_metrics_history.append_snapshot(
            {
                "uptime_seconds": metrics["uptime_seconds"],
                "requests": metrics["total_requests"],
                "errors": metrics["total_errors"],
                "rps": metrics["requests_per_second"],
                "error_rate": metrics["error_rate"],
                "p50_ms": metrics["response_time_ms"].get("p50"),
                "p95_ms": metrics["response_time_ms"].get("p95"),
                "cpu_percent": system.get("cpu_percent"),
                "memory_used_percent": (system.get("memory") or {}).get("used_percent"),
                "disk_used_percent": (system.get("disk") or {}).get("used_percent"),
            },
            base_dir=_data_dir(),
        )
    except (OSError, ValueError, KeyError):
        pass


def _metrics_snapshot_seconds() -> int:
    value = os.environ.get(METRICS_SNAPSHOT_SECONDS_ENV, "")
    try:
        return int(value) if value.strip() else DEFAULT_METRICS_SNAPSHOT_SECONDS
    except ValueError:
        return DEFAULT_METRICS_SNAPSHOT_SECONDS


def _system_snapshot() -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "cpu_count": os.cpu_count(),
    }

    try:
        snapshot["load_average"] = [round(value, 3) for value in os.getloadavg()]
    except OSError:
        snapshot["load_average"] = None

    memory = _linux_memory_snapshot()
    if memory is not None:
        snapshot["memory"] = memory

    cpu_percent = _cpu_percent_snapshot()
    if cpu_percent is not None:
        snapshot["cpu_percent"] = cpu_percent

    disk = _disk_snapshot()
    if disk is not None:
        snapshot["disk"] = disk

    return snapshot


_CPU_TIMES_LOCK = threading.Lock()
_LAST_CPU_TIMES: tuple[int, int] | None = None


def _cpu_percent_snapshot() -> float | None:
    """CPU utilization since the previous metrics call, from /proc/stat deltas."""
    global _LAST_CPU_TIMES
    try:
        with open("/proc/stat", encoding="utf-8") as handle:
            first_line = handle.readline()
    except OSError:
        return None

    parts = first_line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        values = [int(part) for part in parts[1:]]
    except ValueError:
        return None

    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values)

    with _CPU_TIMES_LOCK:
        previous = _LAST_CPU_TIMES
        _LAST_CPU_TIMES = (idle, total)

    if previous is None:
        return None

    idle_delta = idle - previous[0]
    total_delta = total - previous[1]
    if total_delta <= 0:
        return None
    return round(max(0.0, min(100.0, (1 - idle_delta / total_delta) * 100)), 2)


def _disk_snapshot() -> dict[str, Any] | None:
    """Capacity of the filesystem holding the runtime data directory."""
    try:
        usage = shutil.disk_usage(_data_dir())
    except OSError:
        return None
    if usage.total <= 0:
        return None
    return {
        "total_gb": round(usage.total / 1024**3, 2),
        "used_gb": round(usage.used / 1024**3, 2),
        "used_percent": round(usage.used / usage.total * 100, 2),
    }


def _linux_memory_snapshot() -> dict[str, Any] | None:
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return None

    values_kb: dict[str, int] = {}
    for line in lines:
        key, _, value = line.partition(":")
        parts = value.strip().split()
        if not parts:
            continue
        try:
            values_kb[key] = int(parts[0])
        except ValueError:
            continue

    total_kb = values_kb.get("MemTotal")
    available_kb = values_kb.get("MemAvailable")
    if not total_kb or available_kb is None:
        return None

    used_kb = max(total_kb - available_kb, 0)
    return {
        "total_mb": round(total_kb / 1024, 2),
        "available_mb": round(available_kb / 1024, 2),
        "used_mb": round(used_kb / 1024, 2),
        "used_percent": round(used_kb / total_kb * 100, 2),
    }


def _thread_count() -> int:
    task_dir = f"/proc/{os.getpid()}/task"
    try:
        return len(os.listdir(task_dir))
    except OSError:
        return threading.active_count()


def _response_time_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {
            "avg": 0,
            "p50": 0,
            "p95": 0,
            "p99": 0,
        }

    return {
        "avg": round(sum(values) / len(values), 2),
        "p50": round(_percentile(values, 50), 2),
        "p95": round(_percentile(values, 95), 2),
        "p99": round(_percentile(values, 99), 2),
    }


def _percentile(values: list[float], percentile: int) -> float:
    sorted_values = sorted(values)
    index = int((len(sorted_values) - 1) * percentile / 100)
    return sorted_values[index]


def _human_duration(seconds: float) -> str:
    remaining = int(seconds)
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, seconds = divmod(remaining, 60)

    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_query(query_string: bytes | str) -> dict[str, str]:
    if isinstance(query_string, bytes):
        query_string = query_string.decode("utf-8")
    return dict(urllib.parse.parse_qsl(query_string))


def _parse_headers(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    parsed = {}
    for name, value in headers:
        parsed[name.decode("latin-1").lower()] = value.decode("latin-1")
    return parsed


def _parse_json_body(body: bytes) -> dict[str, Any]:
    if not body.strip():
        return {}

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON body") from exc

    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")

    return payload


def _identity_session_login_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    allowed_fields = {"user_id", "label", "ttl_seconds"}
    unsupported = sorted(set(payload) - allowed_fields)
    if unsupported:
        fields = ", ".join(unsupported)
        raise ValueError(f"Unsupported session login field(s): {fields}")

    return {key: payload[key] for key in allowed_fields if key in payload}


def _record_payload_from_body(body: bytes, *, require_id: bool = False) -> dict[str, str]:
    payload = _parse_json_body(body)
    if not payload:
        raise ValueError("Record payload must not be empty")
    return object_records.normalize_record_payload(payload, require_id=require_id)


def _parse_post_payload(
    body: bytes,
    query: dict[str, str],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not body.strip():
        return dict(query)

    if headers is not None and _is_form_content_type(headers):
        payload: dict[str, Any] = _form_fields_payload(body)
        for key, value in query.items():
            payload.setdefault(key, value)
        return payload

    if headers is not None and _is_multipart_content_type(headers):
        payload = object_multipart.parse_multipart(body, headers.get("content-type", ""))
        for key, value in query.items():
            payload.setdefault(key, value)
        return payload

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {**query, "body": body}

    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")

    for key, value in query.items():
        payload.setdefault(key, value)

    return payload


def _is_form_content_type(headers: dict[str, str]) -> bool:
    content_type = headers.get("content-type", "").split(";")[0].strip().lower()
    return content_type == "application/x-www-form-urlencoded"


def _is_multipart_content_type(headers: dict[str, str]) -> bool:
    return object_multipart.is_multipart_content_type(headers.get("content-type", ""))


def _form_fields_payload(body: bytes) -> dict[str, str]:
    try:
        pairs = urllib.parse.parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Form body must be valid UTF-8 form encoding") from exc
    return {name: value for name, value in pairs}


def _admin_execute_method(payload: dict[str, Any]) -> str:
    value = payload.get("method", "GET")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Request JSON field 'method' must be one of GET, POST, PUT, DELETE")

    method = value.strip().upper()
    if method not in {"GET", "POST", "PUT", "DELETE"}:
        raise ValueError("Request JSON field 'method' must be one of GET, POST, PUT, DELETE")
    return method


def _admin_execute_payload(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload.get("payload", {})
    if not isinstance(value, dict):
        raise ValueError("Request JSON field 'payload' must be an object")
    return value


def _optional_payload_bool(payload: dict[str, Any], key: str) -> bool | None:
    if key not in payload:
        return None
    value = payload[key]
    if isinstance(value, bool):
        return value
    raise ValueError(f"Request JSON field '{key}' must be a boolean")


def _payload_text(payload: dict[str, Any], key: str, default: str) -> str:
    value = payload.get(key, default)
    if not isinstance(value, str) or not value.strip():
        return default
    return value


def _required_payload_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Request JSON field '{key}' must be a non-empty string")
    return value


def _created_object_id(payload: dict[str, Any], headers: dict[str, str]) -> str:
    object_id = _optional_payload_text(payload, "object_id")
    if object_id is not None:
        if not validate_object_id(object_id):
            raise ValueError(f"Invalid object ID: {object_id}")
        return object_id

    name = _required_payload_text(payload, "name")
    owner_user_id = _created_object_owner_user_id(payload, headers)
    if owner_user_id is not None:
        object_id = f"u_{owner_user_id}_{name}"
        if parse_user_object_id(object_id) is None:
            raise ValueError(
                "Request JSON field 'name' must start with a letter and contain only "
                "letters, numbers, and underscores for user-scoped objects"
            )
        return object_id

    if not validate_object_id(name):
        raise ValueError(f"Invalid object ID: {name}")
    return name


def _user_created_object_id(payload: dict[str, Any], user_id: str) -> str:
    """POST /objects by a non-admin user: always u_<user_id>_<name>.

    The old server's contract (its shell client sends just
    name + code). An explicit object_id or owner_user_id is accepted only
    when it names the caller's own namespace; anything else is refused
    rather than silently rewritten.
    """
    owner = payload.get("owner_user_id")
    if owner is not None and object_identity_sources.normalize_user_id(owner) != user_id:
        raise PermissionError(f"Users may only create objects they own (owner_user_id {user_id}).")
    explicit = _optional_payload_text(payload, "object_id")
    if explicit is not None:
        parsed = parse_user_object_id(explicit)
        if parsed is None or str(parsed[0]) != user_id:
            raise PermissionError(
                f"Users may only create objects in their own namespace (u_{user_id}_<name>)."
            )
        return explicit
    name = _required_payload_text(payload, "name")
    object_id = f"u_{user_id}_{name}"
    if parse_user_object_id(object_id) is None:
        raise ValueError(
            "Request JSON field 'name' must start with a letter and contain only "
            "letters, numbers, and underscores for user-scoped objects"
        )
    return object_id


def _created_object_owner_user_id(
    payload: dict[str, Any],
    headers: dict[str, str],
) -> str | None:
    if "owner_user_id" in payload:
        value = payload["owner_user_id"]
        if isinstance(value, int):
            owner_user_id = str(value)
        elif isinstance(value, str):
            owner_user_id = value.strip()
        else:
            raise ValueError("Request JSON field 'owner_user_id' must be a positive integer")
        if not owner_user_id.isdigit() or int(owner_user_id) <= 0:
            raise ValueError("Request JSON field 'owner_user_id' must be a positive integer")
        return owner_user_id

    session = _current_identity_session(headers)
    if session is not None and session.user_id.isdigit():
        return session.user_id
    return None


def _source_actor_from_headers(headers: dict[str, str]) -> str:
    session = _current_identity_session(headers)
    if session is not None:
        return session.user_id
    signed_in = _signed_in_user_id(headers)
    if signed_in:
        return signed_in
    return "api"


def _source_author(payload: dict[str, Any], headers: dict[str, str]) -> str:
    """Who a source version is attributed to. The operator may name an
    author (Scroll does); a non-admin user is always recorded as themself,
    so a user cannot sign their change with somebody else's name."""
    actor = _source_actor_from_headers(headers)
    if _is_admin_caller(headers):
        return _payload_text(payload, "author", actor)
    return actor


def _file_write_payload(body: bytes) -> tuple[str, bytes]:
    payload = _parse_json_body(body)
    filename = _optional_payload_text(payload, "name")
    if filename is None:
        filename = _optional_payload_text(payload, "filename")
    if filename is None:
        raise ValueError("Request JSON field 'name' is required")

    content_base64 = payload.get("content_base64")
    if not isinstance(content_base64, str):
        raise ValueError("Request JSON field 'content_base64' must be a base64 string")

    try:
        content = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Request JSON field 'content_base64' must be valid base64") from exc

    max_bytes = _max_object_file_bytes()
    if len(content) > max_bytes:
        raise object_files.ObjectFileTooLargeError(
            f"Object file exceeds max size: {len(content)} bytes > {max_bytes} bytes"
        )
    return filename, content


def _file_delete_filename(query: dict[str, str], body: bytes) -> str:
    filename = _optional_query_text(query, "file")
    if filename is not None:
        return filename

    payload = _parse_json_body(body)
    filename = _optional_payload_text(payload, "name")
    if filename is None:
        filename = _optional_payload_text(payload, "filename")
    if filename is None:
        raise ValueError("Query parameter 'file' or JSON field 'name' is required")
    return filename


def _optional_payload_text(payload: dict[str, Any], key: str) -> str | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Request JSON field '{key}' must be a non-empty string")
    return value


def _policy_payload_from_request(payload: dict[str, Any]) -> dict[str, Any]:
    policy_payload = payload.get("policy", payload)
    if not isinstance(policy_payload, dict):
        raise ValueError("Request JSON field 'policy' must be an object")
    return policy_payload


def _schema_payload_from_request(payload: dict[str, Any]) -> dict[str, Any]:
    schema_payload = payload.get("schema", payload)
    if not isinstance(schema_payload, dict):
        raise ValueError("Request JSON field 'schema' must be an object")
    return schema_payload


def _policy_for_check_request(payload: dict[str, Any]) -> object_permissions.PermissionPolicy:
    if "policy" in payload:
        policy_payload = _policy_payload_from_request(payload)
        return object_permissions.policy_from_dict(policy_payload)

    return object_permission_store.load_policy(_data_dir())


def _optional_record_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    if "record" not in payload or payload["record"] is None:
        return None
    record = payload["record"]
    if not isinstance(record, dict):
        raise ValueError("Request JSON field 'record' must be an object")
    return record


def _optional_datetime_payload(payload: dict[str, Any], key: str) -> datetime | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Request JSON field '{key}' must be an ISO timestamp")

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Request JSON field '{key}' must be an ISO timestamp") from exc

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _payload_int(payload: dict[str, Any], key: str, *, minimum: int | None = None) -> int:
    if key not in payload:
        raise ValueError(f"Request JSON field '{key}' is required")

    value = payload[key]
    if isinstance(value, bool):
        raise ValueError(f"Request JSON field '{key}' must be an integer")

    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Request JSON field '{key}' must be an integer") from exc

    if minimum is not None and parsed < minimum:
        raise ValueError(f"Request JSON field '{key}' must be at least {minimum}")

    return parsed


def _query_int(
    query: dict[str, str],
    key: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = query.get(key)
    if value is None:
        if default is None:
            raise ValueError(f"Query parameter '{key}' is required")
        parsed = default
    else:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise ValueError(f"Query parameter '{key}' must be an integer") from exc

    if minimum is not None and parsed < minimum:
        raise ValueError(f"Query parameter '{key}' must be at least {minimum}")

    if maximum is not None and parsed > maximum:
        raise ValueError(f"Query parameter '{key}' must be at most {maximum}")

    return parsed


def _optional_query_text(query: dict[str, str], key: str) -> str | None:
    if key not in query:
        return None
    value = query[key].strip()
    return value or None


def _required_query_text(query: dict[str, str], key: str) -> str:
    value = _optional_query_text(query, key)
    if value is None:
        raise ValueError(f"Query parameter '{key}' is required")
    return value


def _optional_query_bool(query: dict[str, str], key: str) -> bool | None:
    if key not in query:
        return None

    value = query[key].strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Query parameter '{key}' must be a boolean")


def _ensure_object_source_exists(object_id: str) -> None:
    object_source.get_object_source(object_id)


def _source_write_gate_error(headers: dict[str, str]) -> tuple[int, str] | None:
    if not _env_enabled(SOURCE_WRITES_ENV):
        return (
            403,
            f"Source writes are disabled. Set {SOURCE_WRITES_ENV}=true and {ADMIN_TOKEN_ENV}.",
        )

    return _admin_token_gate_error(headers, f"Source writes require {ADMIN_TOKEN_ENV}.")


def _is_admin_caller(headers: dict[str, str]) -> bool:
    """The operator: the admin token, or an admin session when
    DBBASIC_ENABLE_SESSION_ADMIN_GATES is on. Exactly the callers the
    existing admin gates admit -- an identity-source user never is."""
    return _admin_token_gate_error(headers, "") is None


def _numeric_caller_user_id(headers: dict[str, str]) -> str | None:
    """The non-admin caller's user id when it can own a u_<id>_ namespace.

    Whatever identity path resolved the caller (session, API key, identity
    source, trusted headers), the id must be a positive integer: it IS the
    namespace. Anything else owns no objects.
    """
    subject = _permission_subject(headers)
    return object_identity_sources.normalize_user_id(subject.user_id)


def _caller_owns_user_object(object_id: str, headers: dict[str, str]) -> bool:
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return False
    return _numeric_caller_user_id(headers) == str(parsed[0])


def _foreign_user_object(object_id: str, headers: dict[str, str]) -> bool:
    """True when a non-admin caller addresses someone else's user object.

    The owner rule (docs/http-api-contract.md "User objects"): a user
    object u_<id>_<name> is read, run, changed and destroyed by user <id>
    and by the operator, nobody else -- anonymous callers included.
    Decided from the id alone, before any filesystem access, so neither the
    answer nor its timing can reveal whether the object exists.
    """
    if parse_user_object_id(object_id) is None:
        return False
    if _is_admin_caller(headers):
        return False
    return not _caller_owns_user_object(object_id, headers)


def _foreign_user_object_for_subject(
    object_id: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
) -> bool:
    """`_foreign_user_object` for a subject described rather than signed in
    (POST /permissions/check). The operator is a subject holding one of the
    policy's admin roles: that is the admin token's subject, and an admin
    session's under DBBASIC_ENABLE_SESSION_ADMIN_GATES."""
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return False
    if object_permissions.subject_has_admin_role(subject, policy):
        return False
    return object_identity_sources.normalize_user_id(subject.user_id) != str(parsed[0])


def _foreign_user_object_decision(object_id: str) -> object_permissions.PermissionDecision:
    """The owner rule's refusal as a decision: what /objects/{id} answers."""
    return object_permissions.PermissionDecision.deny(
        f"Object not found: {object_id}", code="not_found", http_status=404)


async def _send_foreign_user_object_not_found(send, object_id: str) -> None:
    """Exactly what executing a missing object answers (404, same body), so
    another user's object is indistinguishable from one that does not exist."""
    await _send_json(
        send,
        {
            "status": "error",
            "error": f"Object not found: {object_id}",
            "correlation_id": object_correlation.current_correlation_id(),
        },
        status=404,
    )


def _user_object_disk_id(object_id: str) -> str | None:
    """The one id a user object's shares are kept under: `u_<n>_<stem>` for
    the source file `users/<n>/<stem>.py` exactly as the directory lists it.
    None when no such file is there.

    resolve_object_id opens `users/<n>/<name>.py`, and what that finds is
    the filesystem's business: on one that ignores case (APFS, NTFS, a
    Docker Desktop bind mount) `u_1_BOOK` is `users/1/book.py`. So the
    spelling is taken from the directory listing, compared as strings, and
    the answer is the same on every filesystem: an exact entry if there is
    one, else an entry that differs only in case, else nothing.
    """
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return None
    user_id, name = parsed
    wanted = f"{name}.py"
    for root in get_object_roots():
        try:
            entries = os.listdir(root / "users" / str(user_id))
        except OSError:
            continue
        if wanted in entries:
            return f"u_{user_id}_{name}"
        folded = sorted(entry for entry in entries if entry.casefold() == wanted.casefold())
        if folded:
            return f"u_{user_id}_{folded[0][:-3]}"
    return None


def _shared_methods(object_id: str, user_id: Any) -> frozenset[str]:
    """The methods a share lets `user_id` call on a user object; empty when
    sharing is off, when there is no such share, and on any failure to read
    the store.

    The store is asked first and by the exact id, and only reads the
    owner's share file: for a caller with no share nothing about the object
    is looked at, so the answer cannot say whether one exists. Only when a
    share matched is the directory read, to confirm that the id asked for
    is the source file's own spelling and not an alias of it.
    """
    if not _env_enabled(USER_OBJECT_SHARING_ENV):
        return frozenset()
    try:
        methods = object_user_shares.allowed_methods(object_id, user_id, base_dir=_data_dir())
    except (OSError, ValueError):
        return frozenset()
    if methods and _user_object_disk_id(object_id) != object_id:
        return frozenset()
    return methods


def _shared_actions(object_id: str, user_id: Any) -> tuple[str, ...]:
    """A share's methods as the permission actions the object routes ask."""
    methods = _shared_methods(object_id, user_id)
    return tuple(sorted({_METHOD_PERMISSION_ACTION[method] for method in methods}))


def _share_admits(object_id: str, headers: dict[str, str], method: str) -> bool:
    """True when the caller is a grantee of this user object for `method`."""
    return method in _shared_methods(object_id, _numeric_caller_user_id(headers))


# Everything /objects/{id} does for an owner besides running the object's
# own method: each query flag the router and its handlers recognise, and
# each POST body `action` the server takes for itself. ONE list, read by
# _shared_run_request, so a request carrying any of them is never admitted
# through a share whatever its method. tests/test_user_object_sharing.py
# reads the router's and the handlers' source and fails when one of them
# starts recognising a flag or an action that is not listed here.
_OBJECT_OWNER_ONLY_PRESENCE_KEYS = frozenset({"version", "file"})
_OBJECT_OWNER_ONLY_TRUE_FLAGS = frozenset({
    "versions", "state", "logs", "source_changes", "changes", "files", "file",
    "schedules", "metadata", "source", "shares", "destroy",
})
_OBJECT_OWNER_ONLY_POST_ACTIONS = frozenset({"rollback"})
# The functions the guard test reads besides the /objects/{id} router.
_OBJECT_ROUTE_HANDLERS = (
    "_handle_object_get", "_handle_object_post", "_handle_object_body_method",
    "_handle_object_source_put", "_handle_object_destroy", "_handle_object_shares",
)


def _shared_run_request(
    object_id: str,
    method: str,
    query: dict[str, str],
    body: bytes,
    headers: dict[str, str],
) -> bool:
    """True when a non-owner's /objects/{id} request is one a share admits.

    A share grants calling the object's own methods and nothing else: what
    the object's code chooses to answer. It never grants the things only
    the owner and the operator see or do -- source, state, logs, files,
    versions, changes, schedules, metadata, the share list, a source write,
    a rollback, a destroy -- because those bypass the object's code, and
    with it whatever the owner wrote to hide from this caller. For each of
    them a grantee gets the stranger's 404.

    The flags are refused on every method, not only the one that reads
    them today: stricter than needed, and it cannot fall behind a handler.
    """
    if any(key in query for key in _OBJECT_OWNER_ONLY_PRESENCE_KEYS):
        return False
    if any(query.get(flag) == "true" for flag in _OBJECT_OWNER_ONLY_TRUE_FLAGS):
        return False
    if not _share_admits(object_id, headers, method):
        return False
    if method == "POST" and body.strip():
        # Asked last, so a stranger's body is never parsed. A body that is
        # not a JSON object is left to the handler (_handle_object_post
        # asks the owner rule again for whatever it parses out of a form).
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("action") in _OBJECT_OWNER_ONLY_POST_ACTIONS:
            return False
    return True


def _share_admits_subject(
    object_id: str,
    subject: object_permissions.PermissionSubject,
    action: str,
    method: str | None,
) -> bool:
    """`_share_admits` for POST /permissions/check, which is asked about an
    action and, optionally, a method. With a method: exactly the route's
    answer for that call. Without one: whether any method the share names
    is gated under this action (GET and POST are both `execute`)."""
    methods = _shared_methods(object_id, subject.user_id)
    if method is not None:
        return method in methods and _METHOD_PERMISSION_ACTION[method] == action.lower()
    return any(_METHOD_PERMISSION_ACTION[name] == action.lower() for name in methods)


def _user_code_isolation_error() -> str | None:
    """None when users may write their own objects' code; otherwise why not.

    User source writes hand a non-operator the ability to put Python on this
    box, so they are allowed only where user objects really run sandboxed
    (object_sandbox: the sandbox launcher, Landlock ABI >= 4, not root). On a host that does not
    qualify the write is refused here, not just when the object later runs.
    DBBASIC_USER_CODE_ISOLATION=unsafe-dev (development machines only) counts
    as available, as it does for running user objects.
    """
    status = object_sandbox.isolation_status()
    if status.get("available"):
        return None
    reason = status.get("reason") or "user objects cannot run sandboxed on this host"
    return f"User source writes need user objects to run sandboxed: {reason}."


def _user_source_write_gate_error(
    headers: dict[str, str],
    object_id: str | None,
) -> tuple[int, str] | None:
    """The gate for a non-admin user writing source into their namespace.

    `object_id` None means "create; the id will be derived from the
    caller". Returns None when the write may proceed.
    """
    user_id = _numeric_caller_user_id(headers)
    if user_id is None:
        return _source_write_gate_error(headers)
    if object_id is not None:
        parsed = parse_user_object_id(object_id)
        if parsed is None or str(parsed[0]) != user_id:
            return (
                403,
                f"Users may only write objects in their own namespace (u_{user_id}_<name>).",
            )
    if not _env_enabled(USER_SOURCE_WRITES_ENV):
        return (
            403,
            f"User source writes are disabled. Set {USER_SOURCE_WRITES_ENV}=true "
            "(only once user objects run sandboxed).",
        )
    isolation_error = _user_code_isolation_error()
    if isolation_error is not None:
        return (403, isolation_error)
    return None


def _object_source_write_gate_error(
    headers: dict[str, str],
    object_id: str,
) -> tuple[int, str] | None:
    """Admin callers keep the operator gate; a non-admin user may write only
    their own u_<id>_ objects, behind the user-writes flag."""
    if _is_admin_caller(headers):
        return _source_write_gate_error(headers)
    if _numeric_caller_user_id(headers) is None:
        return _source_write_gate_error(headers)
    return _user_source_write_gate_error(headers, object_id)


def _file_write_gate_error(headers: dict[str, str]) -> tuple[int, str] | None:
    if not _env_enabled(FILE_WRITES_ENV):
        return (
            403,
            f"File writes are disabled. Set {FILE_WRITES_ENV}=true and {ADMIN_TOKEN_ENV}.",
        )

    return _admin_token_gate_error(headers, f"File writes require {ADMIN_TOKEN_ENV}.")


def _permissions_gate_error(headers: dict[str, str]) -> tuple[int, str] | None:
    return _admin_token_gate_error(headers, f"Permissions API requires {ADMIN_TOKEN_ENV}.")


PERMISSION_POLICY_UNAVAILABLE_CODE = "permission_policy_unavailable"
PERMISSION_POLICY_UNAVAILABLE_MESSAGE = (
    "Permissions are temporarily unavailable; the operator has been alerted."
)


def _policy_unavailable_error(exc: BaseException) -> str:
    if isinstance(exc, OSError):
        return f"Permission policy could not be read: {exc}"
    return f"Permission policy is invalid: {exc}"


def _load_policy_for_request(
    headers: dict[str, str],
) -> tuple[object_permissions.PermissionPolicy | None, str | None]:
    """The policy a permission check runs against, or (None, error) when it cannot be read.

    An invalid or unreadable policy file must not open the box, and must not
    lock out the one caller who can repair it either. The admin token's
    authority never came from the policy (it is the recovery path for a
    broken one), so an admin-token request is decided against the default
    policy, whose admin roles let it through, and the owner can still read,
    run things and PUT /permissions/policy. Everyone else gets a 503
    (_send_policy_unavailable) until the file is fixed. An admin-role user
    signed in with a session is not the admin token: their role is named in
    the policy, so they wait for the repair like everyone else.
    """
    try:
        return object_permission_store.load_policy(_data_dir()), None
    except (OSError, ValueError) as exc:
        error = _policy_unavailable_error(exc)
        if _request_is_operator(headers):
            return object_permissions.PermissionPolicy(), error
        return None, error


async def _send_policy_unavailable(send, headers: dict[str, str], error: str) -> None:
    """503 for a policy that cannot be read; the parse error only for the admin token.

    It used to be a 500 carrying the parse error to every caller. A stranger
    has no use for the detail, and the operator reads it in
    GET /permissions/status anyway.
    """
    payload: dict[str, Any] = {
        "status": "error",
        "error": PERMISSION_POLICY_UNAVAILABLE_MESSAGE,
        "code": PERMISSION_POLICY_UNAVAILABLE_CODE,
    }
    if _request_is_operator(headers):
        payload["error_detail"] = error
    await _send_json(send, payload, status=503)


USER_OBJECT_NOT_SHARED_REASON = "user object is not shared with this caller"
USER_OBJECT_SHARED_REASON = "shared by the object's owner"
# The permission action each of an object's methods is gated under, as
# _handle_object_get / _handle_object_post / _handle_object_body_method and
# the site router choose it.
_METHOD_PERMISSION_ACTION = {
    "GET": object_permissions.EXECUTE,
    "POST": object_permissions.EXECUTE,
    "PUT": object_permissions.UPDATE,
    "DELETE": object_permissions.DELETE,
}


def _object_permission_decision(
    subject: object_permissions.PermissionSubject,
    action: str,
    policy: object_permissions.PermissionPolicy,
    object_id: str,
    *,
    record: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> object_permissions.PermissionDecision:
    """The policy decision for one action on one object.

    The one function that decides for an object: the route gate
    (`_send_permission_denied_if_needed`) and the POST /permissions/check
    simulation both call it, so a preview cannot say "allowed" where the
    gate refuses, or the reverse. `record` and `now` are only ever passed
    by the simulation; the gate asks about the object alone, at the present
    time.

    An object is checked under the collection its name starts with
    (`tools_export` under `tools`), so a rule written for a collection
    covers the collection's objects. A user object `u_<id>_<name>` is named
    by its owner, and `_object_collection` reads the same prefix out of
    `<name>`: `u_1_tools_cli` was checked as a member of `tools`. So a grant
    an operator or a package wrote for the system collection (`allow public
    execute` on `tools`) also granted that action on any user's object whose
    owner happened to pick a name starting `tools_` -- reachable wherever the
    owner rule (`_foreign_user_object`) is not asked first: a site route or
    an override pointing at the object.

    For a user object, an ALLOW rule that names a collection is therefore
    left out of the decision: a user object is in no system collection's
    scope. Nor does an ALLOW rule naming no resource at all (no collection,
    no object_id) open it to anyone but its owner: the old starter policy's
    `registered` read+execute rule granted every signed-in account every
    user object wherever the owner rule was not asked first (snoop F1/F2),
    while the docs said only a rule naming the object shares one. For the
    owner such a rule is kept, so the owner loses nothing. What still grants
    on it is the owner fallback, a rule naming its `object_id` (sharing),
    for the owner a rule naming no resource, and the access mode. DENY rules -- the `owner_fallback` opt-out included -- are kept
    exactly as they were, collection match and all: dropping them would let
    through a request that is refused today, and this change only ever
    refuses more.

    The access mode is narrowed the same way. `public`, `registered` and
    `subscription` allow read and execute with no rule at all, on whatever
    object the gate is asked about, so in those modes a site route to
    `u_1_x` ran it for any caller the mode lets in. For a user object the
    mode's own grant now reaches the owner only. When the mode is what
    allowed somebody else, the question is asked again as `role_based`,
    where only an admin role or an allow rule can say yes (the owner
    fallback cannot: the caller is not the owner); if neither does, the
    request is refused. A decision that was already a refusal is returned
    untouched, status and reason included, so this too only refuses more.
    """
    collection = _object_collection(object_id)
    owner = parse_user_object_id(object_id)
    if owner is None:
        return object_permissions.check_permission(
            subject,
            action,
            policy=policy,
            collection=collection,
            object_id=object_id,
            record=record,
            now=now,
        )
    is_owner = subject.user_id is not None and subject.user_id == str(owner[0])
    # The owner's share list, as the rule it amounts to. It is the only
    # thing besides an operator's own object_id rule that says yes to a
    # non-owner here, and it names one user and this one object, so it
    # cannot widen. Deny rules are asked first by the engine and still win,
    # and a mode's 401 / 402 never arises: a grantee is always signed in.
    shared_actions = () if is_owner else _shared_actions(object_id, subject.user_id)
    if shared_actions:
        policy = dataclasses.replace(
            policy,
            rules=policy.rules + (
                object_permissions.PermissionRule.allow(
                    f"user:{object_identity_sources.normalize_user_id(subject.user_id)}",
                    list(shared_actions),
                    object_id=object_id,
                    reason=USER_OBJECT_SHARED_REASON,
                ),
            ),
        )

    def opens_nothing_here(rule: object_permissions.PermissionRule) -> bool:
        if rule.effect != "allow":
            return False
        if rule.collection is not None:
            return True
        # A wide rule (no collection, no object_id) is kept for the owner
        # only: for anyone else just a rule naming this object_id shares it.
        return rule.object_id is None and not is_owner

    if any(opens_nothing_here(rule) for rule in policy.rules):
        policy = dataclasses.replace(
            policy,
            rules=tuple(rule for rule in policy.rules if not opens_nothing_here(rule)),
        )
    decision = object_permissions.check_permission(
        subject,
        action,
        policy=policy,
        collection=collection,
        object_id=object_id,
        record=record,
        now=now,
    )
    if not decision.allowed or policy.access_mode.lower() == "role_based":
        return decision
    if subject.user_id is not None and subject.user_id == str(owner[0]):
        return decision
    without_mode = object_permissions.check_permission(
        subject,
        action,
        policy=dataclasses.replace(policy, access_mode="role_based"),
        collection=collection,
        object_id=object_id,
        record=record,
        now=now,
    )
    if without_mode.allowed:
        return without_mode
    return object_permissions.PermissionDecision.deny(USER_OBJECT_NOT_SHARED_REASON)


async def _send_permission_denied_if_needed(
    send,
    headers: dict[str, str],
    action: str,
    *,
    object_id: str,
    method: str,
) -> bool:
    if not _permission_checks_enabled():
        return False

    subject = _permission_subject(headers)
    enforced = _permission_enforcement_enabled()
    # The audit label only. A user object is in no collection's scope, so
    # its entry names none: `u_1_appointments` was filed under
    # "appointments", a name its owner chose. The decision still reads the
    # prefix (deny rules naming the collection keep applying).
    collection = None if parse_user_object_id(object_id) else _object_collection(object_id)

    policy, policy_error = _load_policy_for_request(headers)
    decision = None
    if policy is not None:
        try:
            decision = _object_permission_decision(subject, action, policy, object_id)
        except ValueError as exc:
            policy_error = _policy_unavailable_error(exc)
    if decision is None:
        _append_permission_audit_entry(
            action=action,
            object_id=object_id,
            collection=collection,
            method=method,
            subject=subject,
            enforced=enforced,
            error=policy_error,
        )
        if enforced:
            await _send_policy_unavailable(send, headers, policy_error or "")
            return True
        return False

    _append_permission_audit_entry(
        action=action,
        object_id=object_id,
        collection=collection,
        method=method,
        subject=subject,
        enforced=enforced,
        decision=decision,
        error=policy_error,
    )

    if not enforced or decision.allowed:
        return False

    await _send_json(
        send,
        {
            "status": "error",
            "error": decision.reason,
            "code": decision.code,
        },
        status=decision.http_status,
    )
    return True


async def _collection_permission_check(
    send,
    headers: dict[str, str],
    action: str,
    *,
    collection: str,
    method: str,
    record: dict[str, Any] | None = None,
    deny_as_not_found: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """The policy decision for one collection read or write; sends the refusal.

    now: the instant to decide at, when the caller makes more decisions in
    the same request and they must agree (None: the engine reads the clock).

    deny_as_not_found: when given, an enforced deny is answered as a 404 with
    this message instead of the decision's own 401/403. Single-record reads
    pass it after a collection-level check has already passed, so a row the
    caller may not see answers exactly like a row that does not exist and the
    status is no oracle for which ids exist.
    """
    subject = _permission_subject(headers)
    enforced = _permission_enforcement_enabled()

    policy, policy_error = _load_policy_for_request(headers)
    decision = None
    if policy is not None:
        try:
            decision = object_permissions.check_permission(
                subject,
                action,
                policy=policy,
                collection=collection,
                record=record,
                now=now,
            )
        except ValueError as exc:
            policy_error = _policy_unavailable_error(exc)
    if decision is None:
        _append_permission_audit_entry(
            action=action,
            object_id=None,
            collection=collection,
            method=method,
            subject=subject,
            enforced=enforced,
            error=policy_error,
        )
        if enforced:
            await _send_policy_unavailable(send, headers, policy_error or "")
            return None
        return {
            "subject": subject,
            "policy": object_permissions.PermissionPolicy(access_mode="public"),
            "decision": object_permissions.PermissionDecision.deny(policy_error or ""),
            "enforced": enforced,
        }

    _append_permission_audit_entry(
        action=action,
        object_id=None,
        collection=collection,
        method=method,
        subject=subject,
        enforced=enforced,
        decision=decision,
        error=policy_error,
    )

    if enforced and not decision.allowed:
        if deny_as_not_found is not None:
            await _send_json(send, {"status": "error", "error": deny_as_not_found}, status=404)
            return None
        await _send_json(
            send,
            {
                "status": "error",
                "error": decision.reason,
                "code": decision.code,
            },
            status=decision.http_status,
        )
        return None

    return {
        "subject": subject,
        "policy": policy,
        "decision": decision,
        "enforced": enforced,
    }


class FilterParamError(ValueError):
    """One 58 field-filter query param failed validation.

    Covers every case 58's Degradation section calls out as a 400: an
    unknown field, a non-filterable (hidden) field, an unknown operator,
    an oversize `in` list, or a value that fails schema type validation.
    Carries the offending param name so the 400 response can point at it
    rather than making the caller guess which of several filter params
    was the problem.
    """

    def __init__(self, param: str, message: str):
        super().__init__(message)
        self.param = param


def _split_filter_param(raw_key: str) -> tuple[str, str]:
    """Split one query param name into (field, op).

    58's Encoding: `field=value` is an implicit `eq`; `field.op=value` is
    the dotted-suffix form (`status.in=open,assigned`,
    `created_at.gte=2026-07-01`). Schema field names never contain a dot
    (object_schemas._FIELD_NAME_RE), so splitting on the LAST dot is
    unambiguous.
    """
    if "." in raw_key:
        field_name, _, op = raw_key.rpartition(".")
        return field_name, op.strip().lower()
    return raw_key, "eq"


def _schema_field_defs(collection: str) -> dict[str, dict[str, Any]]:
    """Return {field_name: field_def} for a collection's declared schema.

    Empty for a schemaless/derived collection (no manual schema file) --
    callers treat that the same way every other schema-optional check in
    this codebase does: permissive, since there is no declared field list
    to validate a filter's field name or hidden-ness against.
    """
    try:
        schema = object_schemas.get_schema(collection, base_dir=_data_dir())
    except (object_schemas.InvalidSchemaNameError, object_schemas.SchemaNotFoundError):
        return {}
    fields = schema.get("fields") if isinstance(schema, dict) else None
    if not isinstance(fields, list):
        return {}
    return {
        field["name"]: field
        for field in fields
        if isinstance(field, dict) and isinstance(field.get("name"), str)
    }


def _always_filterable(_name: str) -> bool:
    return True


def _filterable_field_predicate(
    collection: str,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    decision: object_permissions.PermissionDecision,
) -> Callable[[str], bool]:
    """Return a predicate: may `subject` use field `name` in a 58 filter?

    58's Permissions Posture: filterable fields = readable fields. A
    field this subject can't read is not filterable either, closing the
    inference channel where filtering a hidden field would probe its
    value via which already-readable rows come back. A field is unreadable
    here for either of two independent reasons, both checked:

    - the matched row-permission rule scopes reads to an explicit
      `fields` allow-list, or denies specific fields via `denied_fields`
      (`decision.fields`/`decision.denied_fields`, from the same READ
      decision `_filter_records_for_permission` uses for row/field
      redaction -- this is the general, record-independent shape of that
      decision, from `_collection_permission_check`);
    - the schema marks the field `hidden` for this subject
      (`object_field_permissions.field_access`, the same check
      `redact_record` applies per record on the way out).

    Admins bypass both, mirroring `check_permission`'s own admin
    short-circuit (an admin's decision already carries no row_filter/
    fields/denied_fields, and admins see every field here too).
    """
    if object_permissions.subject_has_admin_role(subject, policy):
        return _always_filterable

    hidden: set[str] = set()
    for name, field in _schema_field_defs(collection).items():
        access = object_field_permissions.field_access(
            field, subject=subject, policy=policy, record=None
        )
        if access == object_field_permissions.HIDDEN:
            hidden.add(name)

    def is_filterable(name: str) -> bool:
        # The rule lists through the one field test (under dron-1 the
        # decision's lists are already every granting rule's, combined).
        return name not in hidden and object_permissions.rule_allows_field(decision, name)

    return is_filterable


def _unknown_filter_field_message(collection: str, field_name: str, field_defs: dict[str, Any]) -> str:
    """The 400 for a list-route query param that is not a field.

    The usual cause is a caller who expected a text-search parameter
    (`?search=ann`) and got a field filter: on this route every param but
    limit / offset is `field=value` or `field.op=value`, and `q` / `sort`
    are reserved and ignored. Say where search is, and what the fields are,
    so nobody has to read the source to find out.
    """
    names = ", ".join(sorted(field_defs)[:40])
    return (
        f"Unknown filter field '{field_name}'. Every query parameter here other than "
        "limit and offset is a filter, field=value or field.op=value (op: "
        f"{', '.join(sorted(object_permissions.FILTER_OPERATORS))}); fields of {collection}: {names}. "
        f"For text search use GET /api/search?q=...&collections={collection}."
    )


def _parse_collection_record_filters(
    query: dict[str, str],
    *,
    collection: str,
    is_filterable: Callable[[str], bool],
) -> dict[str, list[dict[str, Any]]]:
    """Parse a collection-records GET query string into a normalized 58
    field filter.

    Returns {field: [condition, ...]} -- a LIST of conditions per field
    (each `object_permissions.filter_condition`-shaped) so a range
    (`created_at.gte=X&created_at.lte=Y`, two different query params that
    both name `created_at`) ANDs both conditions instead of the second
    silently overwriting the first. Raises FilterParamError -- caught by
    the caller and turned into a structured 400 -- on any of 58's
    Degradation cases: unknown field, non-filterable field, unknown
    operator, an oversize `in` list, or a value that fails schema type
    validation. Reserved params (FILTER_RESERVED_PARAMS) are skipped, not
    treated as filters.
    """
    field_defs = _schema_field_defs(collection)
    normalized: dict[str, list[dict[str, Any]]] = {}

    for raw_key, raw_value in query.items():
        if raw_key in FILTER_RESERVED_PARAMS:
            continue

        field_name, op = _split_filter_param(raw_key)
        if op not in object_permissions.FILTER_OPERATORS:
            raise FilterParamError(
                raw_key, f"Unknown filter operator '{op}' on field '{field_name}'"
            )
        if field_defs and field_name not in field_defs:
            raise FilterParamError(raw_key, _unknown_filter_field_message(collection, field_name, field_defs))
        if not is_filterable(field_name):
            raise FilterParamError(
                raw_key, f"Field '{field_name}' is not filterable for this subject"
            )

        field_def = field_defs.get(field_name)
        try:
            if op == "in":
                raw_values = [item.strip() for item in raw_value.split(",")]
                if not raw_values or any(item == "" for item in raw_values):
                    raise FilterParamError(
                        raw_key,
                        "Filter operator 'in' requires a non-empty comma-separated list",
                    )
                if len(raw_values) > FILTER_IN_MAX_VALUES:
                    raise FilterParamError(
                        raw_key,
                        f"Filter operator 'in' supports at most {FILTER_IN_MAX_VALUES} values",
                    )
                value: Any = tuple(
                    object_records.normalize_filter_value(field_def, op, item)
                    for item in raw_values
                )
            else:
                value = object_records.normalize_filter_value(field_def, op, raw_value)
        except object_records.InvalidRecordPayloadError as exc:
            raise FilterParamError(raw_key, str(exc)) from exc

        normalized.setdefault(field_name, []).append(
            object_permissions.filter_condition(op, value)
        )

    return normalized


def _row_filter_index_mode() -> str:
    """off | shadow | on, from DBBASIC_ROW_FILTER_INDEX. Anything unset or
    unrecognised is `off` (today's behaviour); the usual truthy spellings
    (TRUE_VALUES) mean `on`."""
    value = os.environ.get(ROW_FILTER_INDEX_ENV, "").strip().lower()
    if value == ROW_FILTER_INDEX_SHADOW:
        return ROW_FILTER_INDEX_SHADOW
    if value in TRUE_VALUES:
        return ROW_FILTER_INDEX_ON
    return ROW_FILTER_INDEX_OFF


# Observability-only counters (the precedent is object_records.
# _INCREMENTAL_CACHE_FOLDS): how many permission-filtered reads were narrowed
# by the index, how many looked at every row, and what shadow mode found.
# Nothing reads them at runtime; tests use them to prove a comparison was
# not vacuous. A Counter over a fixed handful of keys: it cannot grow.
_ROW_FILTER_INDEX_COUNTS: "Counter[str]" = Counter()


class _RowFilterRead:
    """The rows one permission-filtered read will run the engine on, plus
    what the row filter needs to stay consistent with how they were chosen.

    `now` is the instant the read was made for. It MUST be the `now`
    the per-row checks are given: a plan made for one instant is a superset
    only at that instant when a rule carries a time window.
    `shadow_positions` / `shadow_error` are set in shadow mode only.
    """

    __slots__ = ("records", "now", "plan", "narrowed", "shadow_positions", "shadow_error")

    def __init__(
        self,
        records: list[dict[str, str]],
        *,
        now: datetime | None = None,
        plan: object_permissions.RowFilterPlan | None = None,
        narrowed: bool = False,
    ) -> None:
        self.records = records
        self.now = now
        self.plan = plan
        self.narrowed = narrowed
        self.shadow_positions: list[int] | None = None
        self.shadow_error: str | None = None


def _read_records_for_row_filter(
    collection: str,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    now: datetime | None = None,
) -> _RowFilterRead:
    """Read the rows of `collection` that the permission row filter for
    `subject` has to look at. Pair with _filter_records_for_row_read.

    WHY. _filter_records_for_permission runs check_permission once per row
    it is handed, and it used to be handed the whole collection: 10,044
    engine calls and ~94% of a 375 ms request to list forty visible notes
    out of 10,000 (1,000 users, 246 rules), and the same again per
    collection for /api/search, for an anonymous visitor's public rows, and
    for the relation-label fetches a form makes.

    off (default): every row, exactly as before -- this is then just
        object_records.read_collection_records.
    on: object_permissions.plan_row_filter turns the policy and the subject
        into equality lookups that are a SUPERSET of the allowed rows;
        object_records returns only those rows, in file order. The real
        check_permission still decides each one, so this can only ever
        hide a row, never show one -- and tests/test_row_filter_pushdown*.py
        exist to prove it hides none. Whenever the planner or the index
        cannot narrow (see plan_row_filter's fallback list) the read is
        every row again.
    shadow: every row is read and filtered as in `off` and THAT is what is
        served; the index's answer is computed beside it, from the same
        snapshot of the collection, and any difference is recorded
        (_log_row_filter_shadow). The step between off and on.

    The time. One `now` -- the caller's, or taken here -- is used for the
    plan and for every per-row check, in every mode, which is what makes a
    time-windowed rule exact. (Until 2026-12, `off` let each check read the
    clock itself, so a request straddling the instant a rule's window
    opened or closed could decide a row at one instant and redact it at
    another.)

    Raises what read_collection_records raises, at the same point in a
    handler: the planner never raises and the index never adds an error.
    """
    mode = _row_filter_index_mode()
    if now is None:
        now = datetime.now(timezone.utc)
    if mode == ROW_FILTER_INDEX_OFF:
        return _RowFilterRead(
            object_records.read_collection_records(collection, base_dir=_data_dir()),
            now=now,
        )

    if mode == ROW_FILTER_INDEX_ON:
        plan = object_permissions.plan_row_filter(
            subject, object_permissions.READ, policy=policy, collection=collection, now=now
        )
        records, narrowed = object_records.read_collection_records_for_plan(
            collection, plan.groups, base_dir=_data_dir()
        )
        _ROW_FILTER_INDEX_COUNTS["narrowed" if narrowed else "all_rows"] += 1
        return _RowFilterRead(records, now=now, plan=plan, narrowed=narrowed)

    # shadow: the full scan is authoritative; the index only gets compared.
    plan = None
    try:
        plan = object_permissions.plan_row_filter(
            subject, object_permissions.READ, policy=policy, collection=collection, now=now
        )
        groups = plan.groups
        shadow_error = None
    except Exception as exc:  # noqa: BLE001 - shadow must never change a response
        groups = None
        shadow_error = f"planning raised {type(exc).__name__}: {exc}"
    records, positions = object_records.read_collection_records_and_candidates(
        collection, groups, base_dir=_data_dir()
    )
    read = _RowFilterRead(records, now=now, plan=plan)
    read.shadow_positions = positions
    read.shadow_error = shadow_error
    return read


def _filter_records_for_row_read(
    read: _RowFilterRead,
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    redact: bool = True,
) -> list[dict[str, str]]:
    """The permission row filter over what _read_records_for_row_filter
    read, at the instant it was read for. In shadow mode, also compare the
    index's answer and record a difference; what is returned is always the
    full scan's result."""
    allowed = _filter_records_for_permission(
        read.records,
        collection=collection,
        subject=subject,
        policy=policy,
        redact=redact,
        now=read.now,
    )
    if read.shadow_positions is not None or read.shadow_error is not None:
        _row_filter_shadow_check(
            read, allowed, collection=collection, subject=subject, policy=policy, redact=redact
        )
    return allowed


def _row_filter_shadow_check(
    read: _RowFilterRead,
    allowed: list[dict[str, str]],
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    redact: bool,
) -> None:
    """Shadow mode: would the index have produced `allowed`? Never raises
    and never alters `allowed` -- a shadow that can break the request it is
    watching is worse than no shadow."""
    try:
        error = read.shadow_error
        indexed: list[dict[str, str]] | None = None
        if error is None:
            try:
                indexed = _filter_records_for_permission(
                    [read.records[position] for position in read.shadow_positions or ()],
                    collection=collection,
                    subject=subject,
                    policy=policy,
                    redact=redact,
                    now=read.now,
                )
            except Exception as exc:  # noqa: BLE001
                error = f"filtering the candidates raised {type(exc).__name__}: {exc}"
        _ROW_FILTER_INDEX_COUNTS["shadow_compared"] += 1
        if error is None and indexed == allowed:
            return
        _ROW_FILTER_INDEX_COUNTS["shadow_differences"] += 1

        full_ids = [str(record.get("id", "")) for record in allowed]
        index_ids = [str(record.get("id", "")) for record in indexed or ()]
        index_set, full_set = set(index_ids), set(full_ids)
        missing = [record_id for record_id in full_ids if record_id not in index_set]
        extra = [record_id for record_id in index_ids if record_id not in full_set]
        _log_row_filter_shadow(
            {
                "event": "error" if error is not None else "difference",
                "collection": collection,
                "user_id": subject.user_id,
                "plan": read.plan.reason if read.plan is not None else None,
                "full_scan_count": len(allowed),
                "index_count": len(indexed) if indexed is not None else None,
                "candidate_count": len(read.shadow_positions or ()),
                # Ids only, a handful, never record bodies: this row is read
                # by operators, not filtered for the reader's own permissions.
                "missing_from_index": missing[:ROW_FILTER_SHADOW_MAX_IDS] or None,
                "missing_from_index_count": len(missing) or None,
                "only_in_index": extra[:ROW_FILTER_SHADOW_MAX_IDS] or None,
                "only_in_index_count": len(extra) or None,
                "same_rows_different_content_or_order": (
                    True if error is None and not missing and not extra else None
                ),
                "error": error[:500] if error is not None else None,
                "correlation_id": object_correlation.current_correlation_id(),
            }
        )
    except Exception:  # noqa: BLE001
        pass


_ROW_FILTER_SHADOW_LOCK = threading.Lock()
# collection -> time.monotonic() of the last row written for it. Keyed by
# collections that were actually read, so it cannot outgrow the data dir.
_ROW_FILTER_SHADOW_LAST: dict[str, float] = {}
_ROW_FILTER_SHADOW_LOGGED = 0
_ROW_FILTER_SHADOW_SUPPRESSED = 0


def _log_row_filter_shadow(details: dict[str, Any]) -> None:
    """Record one shadow-mode difference in the ops log, throttled.

    BOUNDED, twice over (AGENTS.md: three incidents of a log nobody told
    how big it may get). The ops log itself keeps its newest 5000 rows. On
    top of that this writes at most one row per collection per
    ROW_FILTER_SHADOW_MIN_INTERVAL_SECONDS and at most
    ROW_FILTER_SHADOW_MAX_EVENTS rows in the life of the process; everything
    else is counted and reported as `suppressed_before` on the next row
    that is written. The second bound exists because the cap alone protects
    the disk but not the login lockout, which counts failed logins out of
    that same 5000-row window.
    """
    global _ROW_FILTER_SHADOW_LOGGED, _ROW_FILTER_SHADOW_SUPPRESSED
    collection = str(details.get("collection") or "")
    moment = time.monotonic()
    with _ROW_FILTER_SHADOW_LOCK:
        last = _ROW_FILTER_SHADOW_LAST.get(collection)
        if _ROW_FILTER_SHADOW_LOGGED >= ROW_FILTER_SHADOW_MAX_EVENTS or (
            last is not None and moment - last < ROW_FILTER_SHADOW_MIN_INTERVAL_SECONDS
        ):
            _ROW_FILTER_SHADOW_SUPPRESSED += 1
            _ROW_FILTER_INDEX_COUNTS["shadow_suppressed"] += 1
            return
        _ROW_FILTER_SHADOW_LAST[collection] = moment
        _ROW_FILTER_SHADOW_LOGGED += 1
        first = _ROW_FILTER_SHADOW_LOGGED == 1
        last_allowed = _ROW_FILTER_SHADOW_LOGGED >= ROW_FILTER_SHADOW_MAX_EVENTS
        suppressed, _ROW_FILTER_SHADOW_SUPPRESSED = _ROW_FILTER_SHADOW_SUPPRESSED, 0

    entry = dict(details)
    entry["suppressed_before"] = suppressed or None
    if last_allowed:
        entry["note"] = (
            f"{ROW_FILTER_SHADOW_MAX_EVENTS} rows written by this process; "
            "further differences are counted but not logged until it restarts"
        )
    try:
        object_ops_log.append_event(
            object_ops_log.ROW_FILTER_SHADOW, entry, base_dir=_data_dir()
        )
    except (OSError, ValueError):
        pass
    if first:
        print(
            f"[dbbasic] {ROW_FILTER_INDEX_ENV}=shadow: the row-filter index disagreed with the "
            f"full scan for collection '{collection}'. The full scan was served. "
            f"See GET /admin/ops?kind={object_ops_log.ROW_FILTER_SHADOW}.",
            file=sys.stderr,
        )


def _filter_records_for_permission(
    records: list[dict[str, str]],
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    redact: bool = True,
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """Return the records `subject` may read from `collection` -- the
    permission ROW filter, applied first and unconditionally (58's
    Permissions Posture) ahead of any field filter a caller adds on top.

    `records` is whatever the caller read: the whole collection, or -- when
    it came from _read_records_for_row_filter with the index on -- only the
    rows that could be allowed. Either way every record returned was
    decided here, by the engine. `now` is the instant a narrowed read was
    planned for (None: the engine reads the clock per row, as before).

    `redact=False` skips the per-record field-redaction step (schema
    hidden-field stripping plus the matched rule's fields/denied_fields)
    and returns the row-permitted records with every field still present.
    A 58 field filter MUST be applied to that unredacted form -- see
    _handle_collection_records_get -- so a filter an admin is allowed to
    use on an otherwise-hidden field (_filterable_field_predicate) can
    still see the value to match against; call
    _redact_records_for_permission once filtering is done to get the same
    caller-facing shape a plain read (redact=True, the default) already
    produces in one pass.
    """
    allowed_records: list[dict[str, str]] = []
    for record in records:
        decision = object_permissions.check_permission(
            subject,
            object_permissions.READ,
            policy=policy,
            collection=collection,
            record=record,
            now=now,
        )
        if not decision.allowed:
            continue
        if redact:
            allowed_records.append(
                _apply_record_field_policy(
                    record,
                    decision,
                    collection=collection,
                    subject=subject,
                    policy=policy,
                )
            )
        else:
            allowed_records.append(dict(record))
    return allowed_records


def _record_for_write_answer(
    record: dict[str, Any],
    headers: dict[str, str],
    *,
    collection: str,
    now: datetime | None = None,
) -> tuple[dict[str, Any], bool]:
    """The row a write answers with, as a GET of it by this caller shows it.

    Returns (record, readable). With enforcement on, the stored row goes
    through the same read decision and field redaction as
    _handle_collection_record_get; a caller allowed to write a row but not
    to read it gets its id and nothing else (readable False). Fails closed:
    a policy that cannot be read, or that raises, answers with the id only.
    Unenforced (off or audit), a GET is not redacted, and neither is this.
    """
    if not _permission_enforcement_enabled():
        return record, True
    id_only = {"id": record.get("id")}
    subject = _permission_subject(headers)
    policy, _error = _load_policy_for_request(headers)
    if policy is None:
        return id_only, False
    try:
        decision = object_permissions.check_permission(
            subject,
            object_permissions.READ,
            policy=policy,
            collection=collection,
            record=record,
            now=now,
        )
        if not decision.allowed:
            return id_only, False
        return (
            _apply_record_field_policy(
                record, decision, collection=collection, subject=subject, policy=policy
            ),
            True,
        )
    except ValueError:
        return id_only, False


def _rows_with_readable_fields(
    records: list[dict[str, str]],
    field_names,
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """Keep only the rows on which `subject` may read every one of
    `field_names`, by the same read decision and redaction a GET of each
    row makes.

    A field filter is checked for the collection as a whole first
    (_filterable_field_predicate), but redaction is per row: an own-rows
    rule with no field list beside a role rule with one leaves a field
    readable on the caller's rows and hidden on the rest. Matching the
    filter against a row the caller sees with the field removed would
    answer "this row's hidden value is X" by whether the row came back.

    Admins keep the bypass _filterable_field_predicate gives them.
    """
    if object_permissions.subject_has_admin_role(subject, policy):
        return records
    names = set(field_names)
    kept: list[dict[str, str]] = []
    for record in records:
        decision = object_permissions.check_permission(
            subject,
            object_permissions.READ,
            policy=policy,
            collection=collection,
            record=record,
            now=now,
        )
        if not decision.allowed:
            continue
        # A filtered field the row does not store is still judged: present
        # it (empty) so redaction says whether it would be shown.
        probe = {name: "" for name in names}
        probe.update(record)
        visible = _apply_record_field_policy(
            probe, decision, collection=collection, subject=subject, policy=policy
        )
        if names.issubset(visible.keys()):
            kept.append(record)
    return kept


def _redact_records_for_permission(
    records: list[dict[str, str]],
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    now: datetime,
) -> list[dict[str, str]]:
    """Apply field redaction to an already row-permitted record list.

    The other half of what _filter_records_for_permission's default
    (redact=True) does in one pass, split out so a 58 field filter can run
    BETWEEN row-permission filtering and redaction -- see there.

    `now` is required, and must be the instant the rows were let through
    at: a decision at a later instant can find no rule at all once a
    rule's window has closed, and a refused decision carries no field list,
    so redacting by it would remove nothing. A row that decision refuses is
    dropped here rather than shown whole.
    """
    redacted: list[dict[str, str]] = []
    for record in records:
        decision = object_permissions.check_permission(
            subject,
            object_permissions.READ,
            policy=policy,
            collection=collection,
            record=record,
            now=now,
        )
        if not decision.allowed:
            continue
        redacted.append(
            _apply_record_field_policy(
                record,
                decision,
                collection=collection,
                subject=subject,
                policy=policy,
            )
        )
    return redacted


def _apply_record_field_policy(
    record: dict[str, str],
    decision: object_permissions.PermissionDecision,
    *,
    collection: str | None = None,
    subject: object_permissions.PermissionSubject | None = None,
    policy: object_permissions.PermissionPolicy | None = None,
) -> dict[str, str]:
    if collection is not None and subject is not None and policy is not None:
        return object_access.apply_read_decision(
            record, decision, collection=collection, subject=subject,
            policy=policy, base_dir=_data_dir())
    return object_permissions.apply_rule_field_lists(record, decision)


def _schema_denied_write_fields(
    collection: str,
    submitted_fields,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: dict[str, Any],
    creating: bool = False,
    decisions: tuple[object_permissions.PermissionDecision, ...] = (),
) -> list[str]:
    return object_field_permissions.denied_write_fields(
        collection,
        submitted_fields,
        subject=subject,
        policy=policy,
        record=record,
        creating=creating,
        base_dir=_data_dir(),
        decisions=decisions,
    )


def _field_write_denied_message(fields: list[str]) -> str:
    if len(fields) == 1:
        return f"Record field '{fields[0]}' is not editable for this subject"
    return f"Record fields are not editable for this subject: {', '.join(fields)}"


def _permission_checks_enabled() -> bool:
    return _permission_enforcement_requested() or _permission_audit_enabled()


def _permission_enforcement_enabled() -> bool:
    """A requested enforcement is always effective.

    This used to return True only when the readiness checks passed, and it
    ran on every request (re-reading the identity store and the policy one to
    three times each). When a check failed -- the last session expired, the
    last user was disabled, users.tsv became unreadable, the policy file was
    corrupted or set to `password` mode -- the request ran in shadow mode:
    decided, logged with enforced: false, and served anyway. A box that
    started fenced went open at runtime, silently. Readiness is now
    diagnostics only (_permission_enforcement_problems, the status payloads,
    the readiness watcher); each problem is handled by what the enforced
    request path does about it: 503 for an unreadable policy or identity
    store, the policy's own 401/403 otherwise. Shadow mode exists only when
    the operator asks for it (DBBASIC_ENABLE_PERMISSION_AUDIT alone).
    """
    return _permission_enforcement_requested()


def _permission_audit_enabled() -> bool:
    return _env_enabled(PERMISSION_AUDIT_ENV) or _permission_enforcement_requested()


def _permission_enforcement_requested() -> bool:
    return object_access.enforcement_enabled()


def _permission_mode() -> str:
    """"off", "audit" or "enforced": the one word for what requests get.

    Two flags express three modes: DBBASIC_ENABLE_PERMISSION_ENFORCEMENT
    (enforced; it always audits too) and DBBASIC_ENABLE_PERMISSION_AUDIT
    alone (audit: decisions are logged, requests are served as "off" serves
    them). The status payloads carry the word so nobody has to work it out
    from enabled/requested/blocked.
    """
    if _permission_enforcement_enabled():
        return "enforced"
    if _permission_checks_enabled():
        return "audit"
    return "off"


def _permission_unready_enforcement_allowed() -> bool:
    return _env_enabled(PERMISSION_UNREADY_ENFORCEMENT_ENV)


def _permission_enforcement_blocked() -> bool:
    """Always False: a requested enforcement can no longer be blocked.

    Kept one release so clients that read `enforcement_blocked` / `blocked`
    from the status payloads keep working (docs/http-api-contract.md marks
    the field deprecated).
    """
    return False


def _permission_enforcement_problems() -> list[str]:
    """What is wrong while enforcement is on, and what each does to requests.

    Empty when enforcement is not requested or nothing is wrong. Nothing here
    switches enforcement off; see _permission_enforcement_enabled.
    """
    if not _permission_enforcement_requested():
        return []
    try:
        base_dir = _data_dir()
        return object_permission_status.enforced_problems(
            object_permission_status.policy_status(base_dir=base_dir),
            identity=object_permission_status.identity_status(base_dir=base_dir),
            permissions=_permission_readiness_inputs(),
        )
    except (OSError, ValueError) as exc:
        return [f"The permission status could not be computed: {exc}"]


def _permission_enforcement_fix() -> str:
    return (
        "GET /permissions/status (admin token) shows each problem. "
        "A fresh box starts enforced in this order, before the first start: set "
        f"{ADMIN_TOKEN_ENV}; turn on a sign-in path ({PASSWORD_LOGIN_ENV}=true, "
        "trusted headers, guarded session login or an identity source); save a policy "
        "(object_permission_store.replace_policy(object_permission_store."
        "starter_policy_payload(), base_dir=<data dir>), if you want the starter grants "
        "by hand; with none, every non-admin request is denied until one is saved); then "
        "start, and make the first admin through /setup or with the admin token. "
        f"To serve without enforcement on purpose, set {PERMISSION_ENFORCEMENT_ENV}=false "
        f"({PERMISSION_AUDIT_ENV}=true logs every decision without applying it)."
    )


def _permission_enforcement_problem() -> str | None:
    """The alert sentence for an enforced box with problems, or None when nothing is wrong.

    It used to read "enforcement is BLOCKED, so permissions are NOT being
    enforced", and that was true: the box was serving everything. Now the
    box stays fenced, and the sentence says what the problem does to which
    callers (503s, 401s, only the admin token gets in), never that requests
    run open.
    """
    problems = _permission_enforcement_problems()
    if not problems:
        return None
    return (
        f"Permission enforcement is ON ({PERMISSION_ENFORCEMENT_ENV}=true: every request is "
        f"decided by the policy), and: {' '.join(problems)} {_permission_enforcement_fix()}"
    )


def _note_blocked_permission_enforcement() -> str | None:
    """At boot: say what enforcement is doing. Returns the message when the
    server must refuse to start, else None.

    DBBASIC_REQUIRE_PERMISSION_ENFORCEMENT=true refuses to start unless the
    mode is "enforced" (audit and off both refuse): a hosted, multi-user
    box sets it so a lost or mistyped enforcement flag cannot bring it up
    open. Unset, nothing changes.

    The only refusal left is enforcement without an admin token: the token
    is the way in for every other problem (a corrupt policy, an unreadable
    identity store, no sign-in path), and nothing else works when the policy
    or the store is broken. Every other problem starts the box, enforced,
    with a WARNING. A box that used to start in shadow mode because of one
    of them (with DBBASIC_ALLOW_START_WITH_BLOCKED_ENFORCEMENT) hears here
    that it is now enforced.
    """
    if _env_enabled(REQUIRE_PERMISSION_ENFORCEMENT_ENV) and _permission_mode() != "enforced":
        refusal = (
            f"Refusing to start: {REQUIRE_PERMISSION_ENFORCEMENT_ENV}=true and permission "
            f"enforcement is {_permission_mode()}; set {PERMISSION_ENFORCEMENT_ENV}=true."
        )
        _LOG.error(refusal)
        print(f"[dbbasic] ERROR: {refusal}", file=sys.stderr)
        return refusal
    if _env_enabled(PERMISSION_UNREADY_ENFORCEMENT_ENV):
        print(
            f"[dbbasic] {PERMISSION_UNREADY_ENFORCEMENT_ENV} is no longer needed: requested "
            "enforcement is always enforced. Remove it.",
            file=sys.stderr,
        )
    if not _permission_enforcement_requested():
        return None
    # The token check comes first and outside the diagnostics' safety net: an
    # unexpected error there must not start an enforced box with no way in.
    if not os.environ.get(ADMIN_TOKEN_ENV, ""):
        if not _env_enabled(ALLOW_BLOCKED_ENFORCEMENT_START_ENV):
            refusal = (
                f"Refusing to start: {PERMISSION_ENFORCEMENT_ENV}=true needs {ADMIN_TOKEN_ENV}, "
                "the way in when nobody else can sign in (and the only way to repair a broken "
                f"policy over HTTP). Set it and start again. {_permission_enforcement_fix()}"
            )
            _LOG.error(refusal)
            print(f"[dbbasic] ERROR: {refusal}", file=sys.stderr)
            return refusal
        message = (
            f"starting ENFORCED without {ADMIN_TOKEN_ENV} because "
            f"{ALLOW_BLOCKED_ENFORCEMENT_START_ENV}=true: nobody can use the permissions, "
            "identity or package APIs over HTTP, and the repair for any problem is the shell. "
            "This override no longer runs requests unenforced. To serve without enforcement "
            f"on purpose, set {PERMISSION_ENFORCEMENT_ENV}=false and {PERMISSION_AUDIT_ENV}=true. "
            f"{ALLOW_BLOCKED_ENFORCEMENT_START_ENV} goes away in a later release."
        )
        _LOG.error(message)
        print(f"[dbbasic] ERROR: {message}", file=sys.stderr)
    try:
        problems = _permission_enforcement_problems()
        problem = _permission_enforcement_problem()
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not itself take the box down
        _LOG.error("Permission diagnostics failed at startup: %s", exc)
        print(f"[dbbasic] ERROR: permission diagnostics failed at startup ({exc}); "
              "enforcement is on regardless", file=sys.stderr)
        return None
    _permission_readiness_baseline(problems)
    if [p for p in problems if not p.startswith("No admin token")]:
        _LOG.warning(problem)
        print(f"[dbbasic] WARNING: {problem}", file=sys.stderr)
    _note_deny_all_enforcement()
    return None


PERMISSION_READINESS_WATCH_SECONDS = 60.0
_PERMISSION_READINESS_LOCK = threading.Lock()
# data dir -> (monotonic time of the last check, the problems seen then)
# (None: checked, but no baseline yet -- the first check failed.)
_PERMISSION_READINESS_STATE: dict[str, tuple[float, tuple[str, ...] | None]] = {}


def _permission_readiness_baseline(problems: list[str]) -> None:
    """Remember what startup already reported, so the watcher reports only changes."""
    with _PERMISSION_READINESS_LOCK:
        _PERMISSION_READINESS_STATE[str(_data_dir())] = (time.monotonic(), tuple(problems))


def _permission_readiness_watch(now: float | None = None) -> None:
    """Report a change in the permission problems, at most once a minute per process.

    The readiness checks used to run on every request (three identity-file
    reads per call, one to three calls per request) and to switch
    enforcement off when one failed. They no longer decide anything, but a
    box that drifts -- its last session expires, users.tsv becomes
    unreadable, someone edits the policy -- should still say so where an
    operator looks: an ERROR in the log (stderr too) when a problem appears,
    INFO when it clears, and an ops-log row (GET /admin/ops?kind=
    permission_readiness) for each change. Only when enforcement or audit is
    on. A process that did not run the startup lifespan (which reports the
    problems it starts with) takes its first check as the baseline, and
    /admin/status alerts show the current problems either way. Never raises.
    """
    if not _permission_checks_enabled():
        return
    key = str(_data_dir())
    now = time.monotonic() if now is None else now
    with _PERMISSION_READINESS_LOCK:
        previous = _PERMISSION_READINESS_STATE.get(key)
        if previous is not None and now - previous[0] < PERMISSION_READINESS_WATCH_SECONDS:
            return
        # Claim the slot before the (slow) check so concurrent requests skip it.
        # A check that then raises leaves no baseline (None), never an empty
        # one, or every existing problem would read as "appeared" next time.
        _PERMISSION_READINESS_STATE[key] = (now, previous[1] if previous else None)
    try:
        if _permission_enforcement_requested():
            problems = tuple(_permission_enforcement_problems())
        else:
            problems = tuple(
                object_permission_status.enforcement_readiness(
                    base_dir=_data_dir(), permissions=_permission_readiness_inputs()
                ).get("blockers")
                or ()
            )
    except Exception:  # noqa: BLE001 - a diagnostic must not take a request down
        return
    with _PERMISSION_READINESS_LOCK:
        _PERMISSION_READINESS_STATE[key] = (now, problems)
    if previous is None or previous[1] is None:
        return  # this check is the baseline
    before = previous[1]
    if problems == before:
        return
    appeared = [p for p in problems if p not in before]
    cleared = [p for p in before if p not in problems]
    mode = _permission_mode()
    for item in appeared:
        if mode == "enforced":
            message = f"Permission enforcement is ON, and a problem appeared: {item}"
            _LOG.error(message)
            print(f"[dbbasic] ERROR: {message}", file=sys.stderr)
        else:
            message = f"Permission audit: enforcing now would hit a problem: {item}"
            _LOG.warning(message)
            print(f"[dbbasic] WARNING: {message}", file=sys.stderr)
    for item in cleared:
        _LOG.info("Permission problem cleared: %s", item)
        print(f"[dbbasic] permission problem cleared: {item}", file=sys.stderr)
    try:
        object_ops_log.append_event(
            object_ops_log.PERMISSION_READINESS,
            {
                "mode": mode,
                "problems": list(problems),
                "appeared": appeared or None,
                "cleared": cleared or None,
            },
            base_dir=_data_dir(),
        )
    except (OSError, ValueError):
        pass


def _note_deny_all_enforcement() -> None:
    """At boot: say so when enforcement is on and the policy grants non-admins nothing.

    That is a fresh box before its first policy or package, or a box whose
    policy was emptied. It is enforced, so it is safe (every non-admin request
    is denied; the admin token still works), but an operator who expected a
    site to answer should hear why it does not.
    """
    try:
        if not _permission_enforcement_enabled():
            return
        status = object_permission_status.policy_status(base_dir=_data_dir())
    except Exception:  # noqa: BLE001 - a diagnostic must not itself take the box down
        return
    if object_permission_status.denies_all_non_admin(status):
        print(
            "[dbbasic] permission enforcement is on and the policy has no allow grants: every "
            "non-admin request is denied until a policy is saved (PUT /permissions/policy) or "
            "packages are installed; the admin token still works.",
            file=sys.stderr,
        )


def _permission_subject(headers: dict[str, str]) -> object_permissions.PermissionSubject:
    return _permission_identity(headers)[0]


def _resolve_session_token(token: str | None) -> object_identity.IdentitySession | None:
    """The one door every session token goes through.

    object_identity refuses a session whose user is not active; this adds the
    operator's DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS, which also refuses one
    naming a user id the registry has no row for (a deleted row must not
    leave its sessions working).

    A device token (ddt_) is never a session and is never looked up as one.
    Nor is a replication key (drk_).
    """
    if object_device_tokens.looks_like_device_token(token):
        return None
    if object_replication_keys.looks_like_replication_key(token):
        return None
    try:
        return object_identity.resolve_session_token(
            token,
            base_dir=_data_dir(),
            require_known_user=_env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            raise_account_unusable=True,
        )
    except object_identity.AccountUnusableError as exc:
        _account_unusable(exc, "session")
        return None


def _resolve_api_key_user(token: str | None) -> str | None:
    """The one door every API key goes through; see _resolve_session_token.

    A keys file or users file that cannot be read is IdentityStoreUnavailable
    under enforcement (a 503), never "no such key": that silently made a key
    holder anonymous. Unenforced, it is no key, as before.
    """
    try:
        return object_api_keys.resolve_api_key(
            token,
            base_dir=_data_dir(),
            require_known_user=_env_enabled(REQUIRE_KNOWN_IDENTITY_USERS_ENV),
            raise_unavailable=True,
            raise_account_unusable=True,
        )
    except object_identity.AccountUnusableError as exc:
        _account_unusable(exc, "api_key")
        return None
    except (OSError, ValueError) as exc:
        _identity_store_failed(exc)
        return None


IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS = 2
IDENTITY_STORE_UNAVAILABLE_CODE = "identity_store_unavailable"


class IdentityStoreUnavailable(Exception):
    """A request presented a credential and the identity store could not be read.

    Under enforcement this answers 503 (app() catches it). It used to be
    swallowed: the session lookup's OSError became "no session", so a
    signed-in customer was silently treated as a stranger -- a misleading
    403, or, while the readiness gate still switched enforcement off, every
    row of every collection. Requests with no credential are not affected:
    they are anonymous whether the store is readable or not, and the
    policy decides.
    """


async def _send_identity_store_unavailable(send) -> None:
    await _send_json(
        send,
        {
            "status": "error",
            "error": "Sign-in is temporarily unavailable. Try again shortly.",
            "code": IDENTITY_STORE_UNAVAILABLE_CODE,
            "retry_after": IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS,
        },
        status=503,
        headers=[("retry-after", str(IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS))],
    )


async def _send_identity_store_error(
    send, exc: BaseException, headers: dict[str, str]
) -> None:
    """503 for a read of an identity file that cannot be read, never a 500.

    The file problem (error_detail) goes to the admin token only; a signed-in
    user listing their own API keys gets the bare 503.
    """
    payload: dict[str, Any] = {
        "status": "error",
        "error": "The identity store could not be read.",
        "code": IDENTITY_STORE_UNAVAILABLE_CODE,
    }
    if _request_is_operator(headers):
        payload["error_detail"] = f"Identity store could not be read: {exc}"
    await _send_json(send, payload, status=503)


ACCOUNT_UNUSABLE_CODE = "account_unusable"
ACCOUNT_UNUSABLE_MESSAGE = (
    "This account can't be used right now. Contact the person who runs this server."
)
ACCOUNT_UNUSABLE_LOG_INTERVAL_SECONDS = 60.0
_ACCOUNT_UNUSABLE_LOGGED: dict[tuple[str, str, str, str], float] = {}
_ACCOUNT_UNUSABLE_LOGGED_LOCK = threading.Lock()


class AccountUnusable(Exception):
    """A credential's user belongs to an account whose row is missing or broken.

    object_identity.AccountUnusableError, seen at the credential doors
    (_resolve_session_token, _resolve_api_key_user). Under enforcement it
    answers 403 account_unusable (app() catches it), so the user and the
    operator see why instead of a bare 401/403; otherwise the credential is
    simply refused, as an unreadable store is (_identity_store_failed).
    Never a 500 and never the user's authority. Deliberately not an
    OSError/ValueError: callers that read those as "no credential" or
    "store unreadable" must not swallow it.
    """


def _account_unusable(exc: "object_identity.AccountUnusableError", method: str) -> None:
    """Log an account_unusable ops line (at most one a minute per user,
    account, reason and method) and, under enforcement, raise AccountUnusable."""
    _log_account_unusable(exc, method)
    if _permission_enforcement_enabled():
        raise AccountUnusable(str(exc)) from exc


def _log_account_unusable(exc: "object_identity.AccountUnusableError", method: str) -> None:
    key = (exc.user_id, exc.account_id, exc.reason, method)
    now = time.monotonic()
    with _ACCOUNT_UNUSABLE_LOGGED_LOCK:
        last = _ACCOUNT_UNUSABLE_LOGGED.get(key)
        if last is not None and now - last < ACCOUNT_UNUSABLE_LOG_INTERVAL_SECONDS:
            return
        if len(_ACCOUNT_UNUSABLE_LOGGED) >= 1024:
            _ACCOUNT_UNUSABLE_LOGGED.clear()
        _ACCOUNT_UNUSABLE_LOGGED[key] = now
    _append_ops_auth_event(
        ACCOUNT_UNUSABLE_CODE,
        identifier=exc.account_id,
        user_id=exc.user_id,
        method=method,
        label=f"reason={exc.reason}",
    )


async def _send_account_unusable(send, headers: dict[str, str] | None = None, exc: BaseException | None = None) -> None:
    """403 account_unusable. The detail (which account, why) goes to the
    operator only; the user gets the fixed message."""
    payload: dict[str, Any] = {
        "status": "error",
        "error": ACCOUNT_UNUSABLE_MESSAGE,
        "code": ACCOUNT_UNUSABLE_CODE,
    }
    if exc is not None and headers is not None and _request_is_operator(headers):
        payload["error_detail"] = str(exc)
    await _send_json(send, payload, status=403)


def _identity_store_failed(exc: BaseException) -> None:
    """Raise IdentityStoreUnavailable when enforced; otherwise the old reading (no credential)."""
    if _permission_enforcement_enabled():
        raise IdentityStoreUnavailable(str(exc)) from exc


# --- device tokens (ddt_, object_device_tokens) --------------------------------

DEVICE_TOKEN_INVALID_CODE = "device_token_invalid"
DEVICE_TOKEN_INVALID_MESSAGE = "Device token not accepted."
DEVICE_TOKEN_RATE_LIMITED_CODE = "device_token_rate_limited"
DEVICE_TOKEN_REFUSED_EVENT = "device_token_refused"
DEVICE_TOKEN_RATE_LIMITED_EVENT = "device_token_rate_limited"
# One ops row a minute per address while it is held at 429: each refused
# attempt is still refused, but a client hammering away must not fill the
# ops log the login lockout counts from.
DEVICE_TOKEN_RATE_LIMITED_LOG_SECONDS = 60.0
_DEVICE_TOKEN_RATE_LOGGED: dict[str, float] = {}
_DEVICE_TOKEN_RATE_LOGGED_LOCK = threading.Lock()


class DeviceTokenRefused(Exception):
    """A request presented a device token (ddt_) that is not accepted.

    401 for an unknown, revoked or malformed token; 429 while the client's
    address is over the failure limit. app() answers it, before any object
    runs (_handle_http checks the token first). Never anonymous instead:
    a device that lost its token must hear so, not quietly act as nobody.
    Deliberately not an OSError/ValueError, so no caller that reads those as
    "no credential" can swallow it.
    """

    def __init__(self, status: int, retry_after: int = 0) -> None:
        super().__init__(DEVICE_TOKEN_INVALID_MESSAGE)
        self.status = status
        self.retry_after = retry_after


async def _send_device_token_refused(send, exc: DeviceTokenRefused) -> None:
    if exc.status == 429:
        retry_after = max(int(exc.retry_after), 1)
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Too many failed attempts. Try again later.",
                "code": DEVICE_TOKEN_RATE_LIMITED_CODE,
                "retry_after": retry_after,
            },
            status=429,
            headers=[("retry-after", str(retry_after))],
        )
        return
    await _send_json(
        send,
        {"status": "error", "error": DEVICE_TOKEN_INVALID_MESSAGE, "code": DEVICE_TOKEN_INVALID_CODE},
        status=401,
        headers=[("www-authenticate", 'Bearer error="invalid_token"')],
    )


def _device_token_credential(headers: dict[str, str]) -> str | None:
    """The device token this request presents (Bearer/Token, or the password
    of HTTP Basic), or None. The admin token is never one, even if an
    operator picked an admin token that starts with ddt_."""
    token = _authorization_token(headers)
    if not object_device_tokens.looks_like_device_token(token):
        return None
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if admin_token and _secret_equals(token, admin_token):
        return None
    return token


# The pattern lives in object_secret_mentions, which the minting side also
# imports, so a token is never minted that this check would refuse.
_own_secret_mention_re = object_secret_mentions.own_secret_mention_re


_DEVICE_TOKEN_MENTION_RE = _own_secret_mention_re("ddt_")


def _carries_own_secret(headers: dict[str, str]) -> bool:
    """True when the Authorization header is, wraps or contains a device
    token or a replication key (see _own_secret_mention_re), as written or
    inside Basic. Such a header never leaves the box, whatever else it
    looks like."""
    return (_authorization_mentions(headers, _DEVICE_TOKEN_MENTION_RE)
            or _authorization_mentions(headers, _REPLICATION_KEY_MENTION_RE))


def _authorization_mentions_device_token(headers: dict[str, str]) -> bool:
    """True when the Authorization header seems to carry a device token in
    some form, read leniently: a tab or extra space after the scheme, space
    before it, Basic base64 without padding or in the URL-safe alphabet."""
    return _authorization_mentions(headers, _DEVICE_TOKEN_MENTION_RE)


def _authorization_mentions(headers: dict[str, str], mention: re.Pattern[str]) -> bool:
    """True when the Authorization header mentions this secret: as written, or
    in the base64 of any part of it (any scheme, padded or not, either
    alphabet). Inside a Basic credential the decoded text is "name:password"
    and the lenient mention applies. Anywhere else a decoded match counts only
    as a WHOLE secret (prefix and 32 characters): an API key decodes to 36
    bytes with its first 3 fixed by "dbk_", and a session token to 32, so
    neither can hold one, while the prefix alone turns up in about one random
    key in seven million."""
    authorization = headers.get("authorization", "")
    if not authorization:
        return False
    if mention.search(authorization):
        return True
    whole = _WHOLE_SECRET_RES.get(mention)
    if whole is None:
        return False
    parts = authorization.split()
    is_basic = bool(parts) and parts[0].lower() == "basic"
    for part in parts:
        padded = part + "=" * (-len(part) % 4)
        for altchars in (None, b"-_"):
            try:
                decoded = base64.b64decode(padded, altchars=altchars, validate=True)
            except (ValueError, TypeError):
                continue
            text = decoded.decode("utf-8", "replace")
            if (mention if is_basic else whole).search(text):
                return True
    return False


def _device_token_entry_check(headers: dict[str, str]) -> str | None:
    """The check every HTTP request and WebSocket connection gets before any
    route runs. Returns the device name for a good device token, None when
    the request carries none; raises DeviceTokenRefused (401/429) for a bad
    one, and for a header that mentions a device token in a form no
    credential could be read from (fail closed: never anonymous)."""
    device_token = _device_token_credential(headers)
    if device_token is not None:
        name = _check_device_token_request(device_token)
        _REQUEST_DEVICE.set((device_token, name))
        return name
    if _request_is_operator(headers) or not _authorization_mentions_device_token(headers):
        return None
    _device_token_failed(
        object_device_tokens.REASON_MALFORMED,
        object_device_tokens.presented_hash_prefix(headers.get("authorization", "")),
    )
    raise DeviceTokenRefused(401)  # not reached


def _device_token_failure_limit() -> tuple[int, int]:
    """(failures, window seconds). Not switchable off: a value that is not a
    positive number is the default."""
    def _positive(name: str, default: int) -> int:
        try:
            value = int(os.environ.get(name, "").strip())
        except ValueError:
            return default
        return value if value > 0 else default

    return (
        _positive(DEVICE_TOKEN_FAILURE_LIMIT_ENV, DEFAULT_DEVICE_TOKEN_FAILURE_LIMIT),
        _positive(DEVICE_TOKEN_FAILURE_WINDOW_SECONDS_ENV, DEFAULT_DEVICE_TOKEN_FAILURE_WINDOW_SECONDS),
    )


def _device_token_client_ip() -> str:
    return _REQUEST_CLIENT_IP.get() or "unknown"


def _device_token_failure(ip: str) -> object_rate_limit.RateLimitResult:
    """Count one failure against the address's device-token failure budget;
    not allowed once it is spent. Fails closed: a limiter that cannot read
    its storage says no."""
    limit, window = _device_token_failure_limit()
    return object_rate_limit.check_rate_limit(
        directory=_rate_limit_dir(),
        identity=f"device_token_failures:{ip}",
        limit=limit,
        window_seconds=window,
        fail_closed=True,
    )


def _check_device_token_request(token: str) -> str:
    """The request-level check. Returns the device name.

    The token is checked first: a good token always passes, whatever its
    address has done (behind NAT or CGNAT one attacker must not lock out
    every device). Only a failure counts against the address, and only a
    failure is answered 429 once the address is over its limit."""
    return _device_token_name(token)


def _device_token_name(token: str) -> str:
    """The DNS name a device token was issued for. DeviceTokenRefused (401)
    for a token that is malformed, unknown or revoked; the failure is logged
    (hash prefix only) and counted against the client's address.
    IdentityStoreUnavailable when the store cannot be read, enforced or not:
    a device token never falls back to anonymous. Also
    IdentityStoreUnavailable (503) on a follower whose copy of the token
    store may be out of date (object_replication.device_tokens_stale): a
    token revoked on the primary must not keep working here."""
    stale = object_replication.device_tokens_stale(_data_dir())
    if stale is not None:
        raise IdentityStoreUnavailable(stale)
    try:
        check = object_device_tokens.check_token(token, base_dir=_data_dir())
    except (OSError, ValueError) as exc:
        raise IdentityStoreUnavailable(str(exc)) from exc
    if check.name is not None:
        try:
            refused = _device_token_may_authenticate(check)
        except DnsNamesUnreadable as exc:
            # Fail closed, and do NOT revoke: an unreadable collection says
            # nothing about whether the token is still good.
            _note_dns_names_unreadable(exc, "authenticate")
            raise IdentityStoreUnavailable("dns_names cannot be read") from exc
        if refused is None:
            return check.name
        _revoke_device_token_for_dns_names(check, refused)
        _device_token_failed(object_device_tokens.REASON_REVOKED, check.hash_prefix)
        raise DeviceTokenRefused(401)  # not reached
    _device_token_failed(check.reason, check.hash_prefix)
    raise DeviceTokenRefused(401)  # not reached: _device_token_failed always raises


def _revoke_device_token_for_dns_names(check: object_device_tokens.DeviceTokenCheck, reason: str) -> None:
    """Mark the token revoked in the store (best effort: the request is
    refused either way) with a `device_token_revoked` ops event naming why."""
    try:
        revoked = object_device_tokens.revoke_where(
            lambda row: row.token_hash == check.token_hash, base_dir=_data_dir()
        )
    except (OSError, ValueError, object_replication_journal.NotPrimaryError):
        # A follower cannot revoke (the primary does, and the revoke arrives
        # as an entry); the request is refused all the same.
        return
    for row in revoked:
        _append_ops_auth_event(
            "device_token_revoked", identifier=row.name, user_id="dns_names", method="device_token",
            label=f"reason={reason} hash={row.hash_prefix}",
        )


def _device_token_failed(reason: str, hash_prefix: str) -> None:
    """Log and count one failed device-token attempt, then refuse it: 401,
    or 429 when the address is over its failure limit (or the limiter
    cannot tell)."""
    ip = _device_token_client_ip()
    budget = _device_token_failure(ip)
    if not budget.allowed:
        _note_device_token_rate_limited(ip, hash_prefix)
        raise DeviceTokenRefused(429, budget.retry_after)
    _append_ops_auth_event(
        DEVICE_TOKEN_REFUSED_EVENT,
        identifier=ip,
        method="device_token",
        label=f"reason={reason} hash={hash_prefix}",
    )
    raise DeviceTokenRefused(401)


def _note_device_token_rate_limited(ip: str, hash_prefix: str) -> None:
    now = time.monotonic()
    with _DEVICE_TOKEN_RATE_LOGGED_LOCK:
        last = _DEVICE_TOKEN_RATE_LOGGED.get(ip)
        if last is not None and now - last < DEVICE_TOKEN_RATE_LIMITED_LOG_SECONDS:
            return
        if len(_DEVICE_TOKEN_RATE_LOGGED) >= 1024:
            _DEVICE_TOKEN_RATE_LOGGED.clear()
        _DEVICE_TOKEN_RATE_LOGGED[ip] = now
    _append_ops_auth_event(
        DEVICE_TOKEN_RATE_LIMITED_EVENT,
        identifier=ip,
        method="device_token",
        label=f"hash={hash_prefix}",
    )


# --- replication keys (drk_, object_replication_keys) and the /replication/ routes ---

REPLICATION_KEY_INVALID_CODE = "replication_key_invalid"
REPLICATION_KEY_INVALID_MESSAGE = "Replication key not accepted."
REPLICATION_KEY_RATE_LIMITED_CODE = "replication_key_rate_limited"
REPLICATION_KEY_REFUSED_EVENT = "replication_key_refused"
REPLICATION_KEY_RATE_LIMITED_EVENT = "replication_key_rate_limited"
# Failed drk_ attempts per client address before every failing one from it is
# answered 429. Not switchable off (a value that is not a positive number is
# the default), and a good key on a replication route always passes.
REPLICATION_KEY_FAILURE_LIMIT_ENV = "DBBASIC_REPLICATION_KEY_FAILURE_LIMIT"
REPLICATION_KEY_FAILURE_WINDOW_SECONDS_ENV = "DBBASIC_REPLICATION_KEY_FAILURE_WINDOW_SECONDS"
DEFAULT_REPLICATION_KEY_FAILURE_LIMIT = 20
DEFAULT_REPLICATION_KEY_FAILURE_WINDOW_SECONDS = 900
REPLICATION_KEY_RATE_LIMITED_LOG_SECONDS = 60.0
_REPLICATION_KEY_RATE_LOGGED: dict[str, float] = {}
_REPLICATION_KEY_RATE_LOGGED_LOCK = threading.Lock()
# A snapshot bigger than this is refused (413): seed that collection from a
# backup instead. The whole answer is built in memory.
REPLICATION_SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024
REPLICATION_DEFAULT_LIMIT = 500
_REPLICATION_ROUTES = frozenset({"changes", "snapshot", "digest", "status"})
# The routes the admin token may also read. changes and snapshot hand out
# rows: only a key, with its scope, reads those.
_REPLICATION_ADMIN_ROUTES = frozenset({"digest", "status"})
_REPLICATION_NUMBER_RE = re.compile(r"[0-9]{1,18}")
_REPLICATION_CHAIN_RE = re.compile(r"[0-9a-f]{64}")
_REPLICATION_STREAM_RE = re.compile(r"@device_tokens|[A-Za-z0-9_]{1,64}")
_REPLICATION_KEY_MENTION_RE = _own_secret_mention_re("drk_")

# Per prefix, so each failure charges the right budget; built once.
_WHOLE_SECRET_RES: dict[re.Pattern[str], re.Pattern[str]] = {
    mention: re.compile(mention.pattern.split("|", 1)[1], re.IGNORECASE)
    for mention in (_DEVICE_TOKEN_MENTION_RE, _REPLICATION_KEY_MENTION_RE)
}


class ReplicationKeyRefused(Exception):
    """A request presented a replication key (drk_) that is not accepted
    here: unknown, revoked or malformed, or presented to a route that is not
    a /replication/ route (where no drk_ key is accepted, good or not).

    401, or 429 while the client's address is over the failure limit. app()
    answers it before any route runs. Never anonymous instead. Deliberately
    not an OSError/ValueError, so no caller that reads those as "no
    credential" can swallow it.
    """

    def __init__(self, status: int, retry_after: int = 0) -> None:
        super().__init__(REPLICATION_KEY_INVALID_MESSAGE)
        self.status = status
        self.retry_after = retry_after


async def _send_replication_key_refused(send, exc: ReplicationKeyRefused) -> None:
    if exc.status == 429:
        retry_after = max(int(exc.retry_after), 1)
        await _send_json(
            send,
            {
                "status": "error",
                "error": "Too many failed attempts. Try again later.",
                "code": REPLICATION_KEY_RATE_LIMITED_CODE,
                "retry_after": retry_after,
            },
            status=429,
            headers=[("retry-after", str(retry_after))],
        )
        return
    await _send_json(
        send,
        {"status": "error", "error": REPLICATION_KEY_INVALID_MESSAGE,
         "code": REPLICATION_KEY_INVALID_CODE},
        status=401,
        headers=[("www-authenticate", 'Bearer error="invalid_token"')],
    )


def _replication_key_credential(headers: dict[str, str]) -> str | None:
    """The replication key this request presents (Bearer/Token), or None.
    The admin token is never one, even if an operator picked an admin token
    that starts with drk_."""
    token = _authorization_token(headers)
    if not object_replication_keys.looks_like_replication_key(token):
        return None
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if admin_token and _secret_equals(token, admin_token):
        return None
    return token


def _replication_key_entry_check(headers: dict[str, str], path: str) -> None:
    """The check every HTTP request and WebSocket connection gets before any
    route runs, beside _device_token_entry_check.

    A request that carries no replication key passes untouched. One that
    does is let through ONLY when replication is on, the path is under
    /replication/ and the key is live; the key's row (its scope) is then
    left in _REQUEST_REPLICATION_KEY for the route. Everything else raises
    ReplicationKeyRefused (401, or 429 over the failure limit):

      * a key that is unknown, revoked or malformed, on any path;
      * ANY drk_ credential, good or not, on a path that is not a
        replication route, or with replication off. It is not looked up
        there at all: a drk_ key must never act as another credential, and
        a route outside /replication/ has no use for knowing it is real;
      * a header that mentions a drk_ credential in a form none can be read
        from (Basic, a stray scheme), and a session cookie holding one.

    With replication off this still refuses (it does not fall back to the
    old reading, "an unknown bearer token"): a follower pointed at the wrong
    box must not have its key tried as a session or sent to that box's
    identity source. The store unreadable is IdentityStoreUnavailable (503)."""
    token = _replication_key_credential(headers)
    if token is None:
        if _request_is_operator(headers):
            return
        if _authorization_mentions(headers, _REPLICATION_KEY_MENTION_RE):
            _replication_key_failed(
                object_replication_keys.REASON_MALFORMED,
                object_replication_keys.presented_hash_prefix(headers.get("authorization", "")),
            )
        cookie = _session_cookie_token(headers)
        if object_replication_keys.looks_like_replication_key(cookie):
            _replication_key_failed(
                object_replication_keys.REASON_MALFORMED,
                object_replication_keys.presented_hash_prefix(cookie),
            )
        return
    if not (object_replication_journal.enabled()
            and path.startswith(http_api_contract.REPLICATION_PREFIX)):
        _replication_key_failed("wrong_route",
                                object_replication_keys.presented_hash_prefix(token))
    try:
        check = object_replication_keys.check_key(token, base_dir=_data_dir())
    except (OSError, ValueError) as exc:
        raise IdentityStoreUnavailable(str(exc)) from exc
    if not check.ok:
        _replication_key_failed(check.reason, check.hash_prefix)
    _REQUEST_REPLICATION_KEY.set(check)


def _replication_key_failure_limit() -> tuple[int, int]:
    def _positive(name: str, default: int) -> int:
        try:
            value = int(os.environ.get(name, "").strip())
        except ValueError:
            return default
        return value if value > 0 else default

    return (
        _positive(REPLICATION_KEY_FAILURE_LIMIT_ENV, DEFAULT_REPLICATION_KEY_FAILURE_LIMIT),
        _positive(REPLICATION_KEY_FAILURE_WINDOW_SECONDS_ENV,
                  DEFAULT_REPLICATION_KEY_FAILURE_WINDOW_SECONDS),
    )


def _replication_key_failed(reason: str, hash_prefix: str) -> None:
    """Log and count one failed replication-key attempt, then refuse it:
    401, or 429 when the address is over its failure limit (or the limiter
    cannot tell: it fails closed). The log line carries the address, the
    reason and 8 hex characters of the hash of what was presented, never
    the key. Always raises."""
    ip = _REQUEST_CLIENT_IP.get() or "unknown"
    limit, window = _replication_key_failure_limit()
    budget = object_rate_limit.check_rate_limit(
        directory=_rate_limit_dir(),
        identity=f"replication_key_failures:{ip}",
        limit=limit,
        window_seconds=window,
        fail_closed=True,
    )
    if not budget.allowed:
        now = time.monotonic()
        with _REPLICATION_KEY_RATE_LOGGED_LOCK:
            last = _REPLICATION_KEY_RATE_LOGGED.get(ip)
            quiet = last is not None and now - last < REPLICATION_KEY_RATE_LIMITED_LOG_SECONDS
            if not quiet:
                if len(_REPLICATION_KEY_RATE_LOGGED) >= 1024:
                    _REPLICATION_KEY_RATE_LOGGED.clear()
                _REPLICATION_KEY_RATE_LOGGED[ip] = now
        if not quiet:
            # One ops row a minute per address while it is held at 429.
            _append_ops_auth_event(
                REPLICATION_KEY_RATE_LIMITED_EVENT, identifier=ip, method="replication_key",
                label=f"hash={hash_prefix}",
            )
        raise ReplicationKeyRefused(429, budget.retry_after)
    _append_ops_auth_event(
        REPLICATION_KEY_REFUSED_EVENT, identifier=ip, method="replication_key",
        label=f"reason={reason} hash={hash_prefix}",
    )
    raise ReplicationKeyRefused(401)


# changes and snapshot read rows and take locks writers wait on. One key gets
# one of them at a time in each server process: a second while the first is
# still being answered is 429 `replication_busy`, so a key cannot stack up
# scans. A follower pulls in sequence and never meets it. digest and status
# are not counted. A slot nobody gave back (it should not happen) frees
# itself after REPLICATION_SLOT_STALE_SECONDS, so a key cannot be locked out.
REPLICATION_BUSY_CODE = "replication_busy"
REPLICATION_SLOT_STALE_SECONDS = 300.0
_REPLICATION_ONE_AT_A_TIME = frozenset({"changes", "snapshot"})
_REPLICATION_SLOTS: dict[str, float] = {}
_REPLICATION_SLOTS_LOCK = threading.Lock()


def _replication_slot_take(key_id: str) -> tuple[str, float] | None:
    now = time.monotonic()
    with _REPLICATION_SLOTS_LOCK:
        taken = _REPLICATION_SLOTS.get(key_id)
        if taken is not None and now - taken < REPLICATION_SLOT_STALE_SECONDS:
            return None
        _REPLICATION_SLOTS[key_id] = now
    return key_id, now


def _replication_slot_release(key_id: str, taken: float) -> None:
    with _REPLICATION_SLOTS_LOCK:
        if _REPLICATION_SLOTS.get(key_id) == taken:
            del _REPLICATION_SLOTS[key_id]


class _ReplicationBadRequest(ValueError):
    """A replication request whose parameters cannot be used (400)."""


def _replication_number(query: dict[str, str], key: str, *, default: int | None = None,
                        minimum: int = 0, maximum: int | None = None) -> int:
    """A whole number written in plain ASCII digits. int() alone also takes
    "+5", " 5", "1_000" and other scripts' digits; a cursor is none of those."""
    value = query.get(key)
    if value is None:
        if default is None:
            raise _ReplicationBadRequest(f"Query parameter '{key}' is required")
        return default
    if not _REPLICATION_NUMBER_RE.fullmatch(value):
        raise _ReplicationBadRequest(f"Query parameter '{key}' must be a whole number")
    parsed = int(value)
    if parsed < minimum or (maximum is not None and parsed > maximum):
        allowed = f"at least {minimum}" if maximum is None else f"from {minimum} to {maximum}"
        raise _ReplicationBadRequest(f"Query parameter '{key}' must be {allowed}")
    return parsed


def _replication_error(error: str, **more: Any) -> dict[str, Any]:
    return {"status": "error", "error": error, **more}


def _replication_role(base_dir: str) -> tuple[str, dict[str, Any]]:
    """(role, state.json or {}). A box whose journal has no entry yet has no
    state file and is the primary of epoch 1."""
    state = object_replication_journal.read_state(base_dir) or {}
    return str(state.get("role") or object_replication_journal.ROLE_PRIMARY), state


def _replication_not_primary(role: str, state: dict[str, Any], epoch: int) -> dict[str, Any]:
    primary = state.get("primary")
    fenced_by = state.get("fenced_by")
    if role == object_replication_journal.ROLE_FENCED and isinstance(fenced_by, dict):
        # A fenced box names the box that replaced it, so its followers can
        # tell (and a person promoting one of them is warned).
        primary = fenced_by.get("primary")
    return _replication_error("not_primary", role=role,
                              primary=primary if isinstance(primary, str) else None, epoch=epoch)


def _replication_schemas(base_dir: str, names: frozenset[str]) -> dict[str, str | None]:
    """schema_sha256 of each stream in scope, so a follower checks on every
    pull that it holds the rules the rows are written under (None for one
    whose schema cannot be read just now)."""
    roots = get_object_roots()
    schemas: dict[str, str | None] = {}
    for name in sorted(names):
        try:
            schemas[name] = object_replication_journal.schema_sha256(base_dir, name, roots=roots)
        except Exception:  # noqa: BLE001 - the follower skips what it is not told
            schemas[name] = None
    return schemas


def _replication_changes(query: dict[str, str], granted: frozenset[str],
                         replicated: frozenset[str]) -> tuple[int, dict[str, Any]]:
    journal = object_replication_journal
    after = _replication_number(query, "after")
    epoch = _replication_number(query, "epoch", minimum=1)
    limit = _replication_number(query, "limit", default=REPLICATION_DEFAULT_LIMIT, minimum=1,
                                maximum=journal.MAX_READ_LIMIT)
    chain = query.get("chain", "")
    if chain and not _REPLICATION_CHAIN_RE.fullmatch(chain):
        raise _ReplicationBadRequest(
            "Query parameter 'chain' must be the 64 lowercase hex characters of an entry's "
            "hash (empty for after=0)")
    base_dir = _data_dir()
    # The scope is what the key names AND this box replicates: a stream that
    # is in neither is a stub, whatever the journal still holds of it.
    result = journal.read_after(base_dir, after, epoch, chain, limit=limit,
                                scope=granted & replicated)
    status = result["status"]
    if status == "ok":
        # The hash of entry last_seq: what the next request sends as `chain`.
        # A reader should still check each entry's `prev` itself.
        entries = result["entries"]
        if not entries:
            last_hash = chain
        elif "skip" in entries[-1]:
            last_hash = entries[-1]["hash"]
        else:
            last_hash = journal.line_hash(journal.encode_entry(entries[-1]))
        return 200, {
            "status": "ok", "epoch": result["epoch"], "entries": entries,
            "last_seq": result["last_seq"], "chain": last_hash,
            "head_seq": result["head_seq"], "oldest_seq": result["oldest_seq"],
            "has_more": result["has_more"],
            "schemas": _replication_schemas(base_dir, granted & replicated),
        }
    if status == "not_primary":
        _role, state = _replication_role(base_dir)
        return 409, _replication_not_primary(str(result["role"]), state, result["epoch"])
    if status == "gone":
        if epoch > int(result["epoch"]):
            # A reader says a higher epoch exists. It must not fence this box
            # by itself (a leaked read-only key must not stop writes): it is
            # logged and the peers are asked (object_replication.request_probe).
            object_replication.request_probe(base_dir, reason=f"a pull asked for epoch {epoch}")
        return 410, _replication_error("cursor_gone", oldest_seq=result["oldest_seq"],
                                       head_seq=result["head_seq"], epoch=result["epoch"])
    if status in {"chain_mismatch", "follower_ahead"}:
        return 409, _replication_error(status, epoch=result["epoch"],
                                       head_seq=result["head_seq"])
    raise object_replication_journal.ReplicationError(f"read_after answered {status!r}")


def _replication_stream_name(value: str, key: str) -> str:
    if not _REPLICATION_STREAM_RE.fullmatch(value):
        raise _ReplicationBadRequest(
            f"Query parameter '{key}' must name a collection (letters, digits and "
            f"underscores) or {object_replication_journal.DEVICE_TOKENS_STREAM}")
    return value


def _replication_snapshot(query: dict[str, str], granted: frozenset[str],
                          replicated: frozenset[str]) -> tuple[int, dict[str, Any]]:
    journal = object_replication_journal
    raw = query.get("collection")
    if raw is None:
        raise _ReplicationBadRequest("Query parameter 'collection' is required")
    name = _replication_stream_name(raw, "collection")
    # Scope first, and the same answer whether or not the collection exists:
    # a key learns nothing about a collection it does not name.
    if name not in granted:
        return 403, _replication_error("out_of_scope", collection=name)
    if name not in replicated:
        return 404, _replication_error("collection_not_replicated", collection=name)
    base_dir = _data_dir()
    role, state = _replication_role(base_dir)
    if role != journal.ROLE_PRIMARY:
        return 409, _replication_not_primary(role, state, journal.bounds(base_dir)["epoch"])
    roots = get_object_roots()
    if name == journal.DEVICE_TOKENS_STREAM:
        snapshot = object_device_tokens.replication_snapshot(base_dir=base_dir)
    else:
        if name not in object_collections.existing_collection_names(base_dir=base_dir,
                                                                    roots=roots):
            return 404, _replication_error("unknown_collection", collection=name)
        try:
            snapshot = object_records.replication_snapshot(
                name, base_dir=base_dir, roots=roots,
                max_file_bytes=REPLICATION_SNAPSHOT_MAX_BYTES)
        except object_records.ReplicationSnapshotTooLargeError:
            # Refused before a row is read or the write lock is taken.
            return 413, _replication_error("snapshot_too_large", collection=name,
                                           limit_bytes=REPLICATION_SNAPSHOT_MAX_BYTES)
    return 200, {
        "status": "ok", "collection": name, "epoch": snapshot["epoch"], "seq": snapshot["seq"],
        "chain": snapshot["chain"], "fields": snapshot["fields"],
        "schema_sha256": journal.schema_sha256(base_dir, name, roots=roots),
        "count": len(snapshot["records"]), "records": snapshot["records"],
    }


def _replication_digest(query: dict[str, str], granted: frozenset[str],
                        replicated: frozenset[str]) -> tuple[int, dict[str, Any]]:
    journal = object_replication_journal
    raw = query.get("collections")
    if raw is None:
        names = sorted(granted & replicated)
    else:
        names = sorted({_replication_stream_name(part.strip(), "collections")
                        for part in raw.split(",") if part.strip()})
        if not names:
            raise _ReplicationBadRequest("Query parameter 'collections' names no collection")
    for name in names:
        if name not in granted:
            return 403, _replication_error("out_of_scope", collection=name)
    for name in names:
        if name not in replicated:
            return 404, _replication_error("collection_not_replicated", collection=name)
    base_dir = _data_dir()
    roots = get_object_roots()
    role, _state = _replication_role(base_dir)
    settle = role == journal.ROLE_PRIMARY
    collections: dict[str, Any] = {}
    for name in names:
        if name == journal.DEVICE_TOKENS_STREAM:
            digest = object_device_tokens.replication_digest(base_dir=base_dir, settle=settle)
        else:
            digest = object_records.replication_digest(name, base_dir=base_dir, roots=roots,
                                                       settle=settle)
        digest["schema_sha256"] = journal.schema_sha256(base_dir, name, roots=roots)
        collections[name] = digest
    return 200, {"status": "ok", "role": role, "epoch": journal.bounds(base_dir)["epoch"],
                 "collections": collections}


def _replication_status(query: dict[str, str], granted: frozenset[str],
                        replicated: frozenset[str]) -> tuple[int, dict[str, Any]]:
    journal = object_replication_journal
    base_dir = _data_dir()
    role, state = _replication_role(base_dir)
    bounds = journal.bounds(base_dir)
    by_key = _REQUEST_REPLICATION_KEY.get() is not None
    if by_key and not granted & replicated:
        # A key that can read nothing here (its collections are not
        # replicated on this box) is told which box it reached and no more:
        # not how busy the journal is, nor where the primary lives.
        return 200, {"status": "ok", "role": role, "epoch": bounds["epoch"]}
    if role != journal.ROLE_PRIMARY:
        # What state.json says. The follower's lag and health fields arrive
        # with the follower itself.
        payload: dict[str, Any] = {"status": "ok", "role": role, "epoch": bounds["epoch"]}
        primary = state.get("primary")
        payload["primary"] = primary if isinstance(primary, str) else None
        if role == journal.ROLE_FENCED and isinstance(state.get("fenced_by"), dict):
            payload["fenced_by"] = state["fenced_by"]
            aside = state.get("set_aside") if isinstance(state.get("set_aside"), dict) else {}
            payload["set_aside"] = {key: aside.get(key) for key in (
                "count", "first_seq", "last_seq", "exact")}
        return 200, payload
    answer = {
        "status": "ok", "role": role, "epoch": bounds["epoch"],
        "epoch_started_after_seq": int(state.get("epoch_started_after_seq") or 0),
        # The hash of the entry the epoch started after (a promoted box's
        # old-primary position): what fencing checks the set-aside against.
        "epoch_chain": str(state.get("epoch_chain") or ""),
        # Collections whose snapshot (a reseed before the promotion) holds
        # entries past epoch_started_after_seq: {collection: through seq}.
        "epoch_floors": dict(state.get("epoch_floors") or {}),
        "head_seq": bounds["head_seq"], "oldest_seq": bounds["oldest_seq"],
        # Only what this caller may read: a key is not told what else replicates.
        "collections": sorted(granted & replicated),
    }
    if not by_key:
        # The size of the whole journal covers streams a key may not read.
        answer["journal_bytes"] = bounds["bytes"]
    return 200, answer


_REPLICATION_ANSWERS = {
    "changes": _replication_changes,
    "snapshot": _replication_snapshot,
    "digest": _replication_digest,
    "status": _replication_status,
}


def _replication_answer(route: str, query: dict[str, str], granted: frozenset[str],
                        replicated: frozenset[str]) -> tuple[int, bytes]:
    """One replication read, encoded. Runs in a thread (it takes file
    locks). A snapshot over REPLICATION_SNAPSHOT_MAX_BYTES is 413."""
    status, payload = _REPLICATION_ANSWERS[route](query, granted, replicated)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if route == "snapshot" and status == 200 and len(body) > REPLICATION_SNAPSHOT_MAX_BYTES:
        status = 413
        body = json.dumps(_replication_error(
            "snapshot_too_large", collection=payload["collection"], count=payload["count"],
            limit_bytes=REPLICATION_SNAPSHOT_MAX_BYTES)).encode("utf-8")
    return status, body


async def _handle_replication(send, method: str, route: str, query: dict[str, str],
                              headers: dict[str, str]) -> None:
    """GET /replication/{changes,snapshot,digest,status}: what a follower
    reads from the primary (docs/http-api-contract.md, "Replication").

    Reached only with replication on. The caller is a replication key that
    _replication_key_entry_check already accepted (its scope decides what it
    sees), or, for digest and status only, the admin token itself. Nothing
    else: a session, an API key, a device token or nobody is 401. No
    permission subject is ever built here and no object runs; the answers
    come from the journal and the stored rows. Read-only, except that a
    snapshot or digest first settles a write that died half way, exactly as
    the next writer would."""
    if route not in _REPLICATION_ROUTES:
        await _send_json(send, {"status": "error", "error": "Not found"}, status=404)
        return
    if method != "GET":
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405,
                         headers=[("allow", "GET")])
        return
    replicated = object_replication_journal.replicated_streams()
    key = _REQUEST_REPLICATION_KEY.get()
    if key is not None:
        granted = key.collections
    elif _request_is_operator(headers):
        if route not in _REPLICATION_ADMIN_ROUTES:
            await _send_json(
                send, _replication_error("replication_key_required"), status=403)
            return
        granted = replicated
    else:
        await _send_json(
            send, {"status": "error", "error": "Unauthorized"}, status=401,
            headers=[("www-authenticate", "Bearer")])
        return
    slot = None
    if key is not None and route in _REPLICATION_ONE_AT_A_TIME:
        slot = _replication_slot_take(str(key.key_id))
        if slot is None:
            await _send_json(
                send,
                {"status": "error", "error": "A request with this key is still being answered.",
                 "code": REPLICATION_BUSY_CODE, "retry_after": 1},
                status=429, headers=[("retry-after", "1")])
            return

    def answer() -> tuple[int, bytes]:
        try:
            return _replication_answer(route, query, granted, replicated)
        finally:
            if slot is not None:
                _replication_slot_release(*slot)

    try:
        try:
            status, body = await asyncio.to_thread(answer)
        except asyncio.CancelledError:
            # The caller went away. If the thread never started, nothing else
            # would give the slot back (a second release is harmless).
            if slot is not None:
                _replication_slot_release(*slot)
            raise
    except _ReplicationBadRequest as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (object_replication_journal.ReplicationError, OSError, ValueError) as exc:
        # The journal (or a store) cannot answer. Said in full on the box,
        # never to the caller: the text may name paths.
        print(f"[dbbasic] replication: {route} could not be answered ({exc})",
              file=sys.stderr, flush=True)
        await _send_json(send, _replication_error("replication_unavailable"), status=503,
                         headers=[("retry-after", "30")])
        return
    await _send_response(
        send, status=status,
        headers=[("content-type", "application/json; charset=utf-8"),
                 ("cache-control", "no-store")],
        body=body)


async def _handle_admin_replication_keys(send, method: str, key_id: str | None, body: bytes,
                                         headers: dict[str, str]) -> None:
    """Issue (POST, the raw key returned ONCE), list (GET) and revoke
    (DELETE /admin/replication/keys/{key_id}) replication keys. The admin
    gate only, as every /admin route. Reached only with replication on."""
    if (method == "DELETE") != (key_id is not None) or method not in {"GET", "POST", "DELETE"}:
        await _send_json(send, {"status": "error", "error": "Method not allowed"}, status=405)
        return
    gate_error = _admin_token_gate_error(headers, f"Replication keys require {ADMIN_TOKEN_ENV}.")
    if gate_error is not None:
        status, message = gate_error
        await _send_json(send, {"status": "error", "error": message}, status=status)
        return
    session = _current_identity_session(headers)
    actor = session.user_id if session is not None and session.user_id else "admin_token"
    base_dir = _data_dir()
    no_store = [("cache-control", "no-store")]
    name: Any = None
    collections: Any = None
    if method == "POST":
        try:
            payload = _parse_json_body(body)
        except ValueError as exc:
            await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
            return
        unknown = sorted(set(payload) - {"name", "collections"})
        if unknown:
            await _send_json(send, {"status": "error", "error": f"Unknown field: {unknown[0]}"},
                             status=400)
            return
        name, collections = payload.get("name"), payload.get("collections")
    try:
        if method == "GET":
            keys = object_replication_keys.list_keys(base_dir=base_dir)
            await _send_json(send, {"status": "ok", "keys": keys, "count": len(keys)},
                             headers=no_store)
            return
        if method == "DELETE":
            revoked = object_replication_keys.revoke_key(key_id, base_dir=base_dir)
            if revoked is None:
                await _send_json(send, {"status": "error", "error": "No such replication key"},
                                 status=404)
                return
            _append_ops_auth_event(
                "replication_key_revoked", identifier=revoked.key_id, user_id=actor,
                method="replication_key_admin", label=f"name={revoked.name}")
            await _send_json(send, {"status": "ok", "key": revoked.public()}, headers=no_store)
            return
        row, raw_key = object_replication_keys.issue_key(name, collections, base_dir=base_dir)
    except object_replication_keys.KeyLimitReached as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=409)
        return
    except object_replication_keys.InvalidReplicationKeyError as exc:
        await _send_json(send, {"status": "error", "error": str(exc)}, status=400)
        return
    except (OSError, ValueError) as exc:
        print(f"[dbbasic] replication: the key store could not be used ({exc})",
              file=sys.stderr, flush=True)
        await _send_json(
            send, {"status": "error", "error": "The replication key store cannot be used."},
            status=503)
        return
    _append_ops_auth_event(
        "replication_key_issued", identifier=row.key_id, user_id=actor,
        method="replication_key_admin",
        label=f"name={row.name} collections={','.join(row.collections)}")
    answer = {"status": "ok", **row.public(), "key": raw_key}
    not_replicated = sorted(set(row.collections) - object_replication_journal.replicated_streams())
    if not_replicated:
        # Not refused: the setting may name them later. Until it does the key
        # reads nothing of them.
        answer["not_replicated"] = not_replicated
    await _send_json(send, answer, status=201, headers=no_store)


def _identity_source_principal(
    headers: dict[str, str],
    *,
    raise_unavailable: bool = False,
) -> object_identity_sources.Principal | None:
    """The principal a configured identity source vouches for, or None.

    Fail closed: no sources configured, a source error, or a policy we
    cannot read all end in None or in a principal with no roles. The
    policy's admin_roles are stripped as well as the fixed admin names, so
    nothing an upstream says can make the caller admin here.
    """
    sources = object_identity_sources.configured_sources()
    if not sources:
        return None
    token = _authorization_token(headers) or ""
    if (token.startswith(object_api_keys.TOKEN_PREFIX)
            or object_device_tokens.looks_like_device_token(token)
            or object_replication_keys.looks_like_replication_key(token)
            or _carries_own_secret(headers)):
        # This box's own credential shape, valid or not (an unknown or
        # revoked key, device token or replication key): it never leaves
        # the box.
        return None
    try:
        policy = object_permission_store.load_policy(_data_dir())
        forbidden: tuple[str, ...] = tuple(policy.admin_roles)
        strip_all_roles = False
    except (OSError, ValueError):
        forbidden, strip_all_roles = (), True
    try:
        principal = object_identity_sources.resolve_principal(
            headers, sources, forbidden_roles=forbidden, raise_unavailable=raise_unavailable
        )
    finally:
        # Also when the upstream was unavailable (the caller gets 503): that
        # is a reason too. The note changes no answer, and a failure to write
        # the ops row must not turn that 503 (or any answer) into a 500.
        try:
            _note_identity_audience_refusals(sources)
        except Exception:
            pass
    if principal is not None and strip_all_roles:
        principal = dataclasses.replace(
            principal, roles=(), dropped_roles=principal.roles + principal.dropped_roles
        )
    return principal


# An identity upstream that refuses this server's verify requests (403: a
# wrong or missing shared secret, an audience it does not serve), or answers
# 200 without this server's audience, or with something that is not a JSON
# object, authenticates nobody (object_identity_sources). Without a sign of
# it, that looks like "everyone is logged out" with nothing pointing at the
# cause. One event for all of these; the row's reason tells them apart.
IDENTITY_AUDIENCE_OPS_EVENT = "identity_source_audience_refused"
IDENTITY_AUDIENCE_OPS_SECONDS = 60.0
# How long after the last such answer /admin/status keeps saying so.
IDENTITY_AUDIENCE_ALERT_SECONDS = 600.0
# (source, reason) -> (monotonic time of the last ops row, refusals counted by then).
_IDENTITY_AUDIENCE_LOGGED: dict[tuple[str, str], tuple[float, int]] = {}
_IDENTITY_AUDIENCE_LOGGED_LOCK = threading.Lock()


def _identity_audience_refusals(sources=None) -> list[tuple[str, str, int, float]]:
    """(source name, reason, refusals so far, seconds since the last) for
    every source whose upstream refused this server or answered without the
    expected audience.
    Never raises."""
    found: list[tuple[str, str, int, float]] = []
    try:
        if sources is None:
            sources = object_identity_sources.configured_sources()
        for source in sources:
            read = getattr(source, "audience_refusals", None)
            if not callable(read):
                continue
            name = str(getattr(source, "name", "") or "identity_source")
            for reason, (count, age) in sorted(read().items()):
                found.append((name, str(reason), int(count), float(age)))
    except Exception:  # noqa: BLE001 -- reporting must not break a request
        return []
    return found


def _note_identity_audience_refusals(sources) -> None:
    """One AUTH ops row a minute per source and reason while the upstream
    answers without the expected audience. The row holds the reason, the
    source name and a count -- nothing from the token or the answer. Never
    raises, and changes nothing about the refusal."""
    for name, reason, count, _age in _identity_audience_refusals(sources):
        key = (name, reason)
        now = time.monotonic()
        with _IDENTITY_AUDIENCE_LOGGED_LOCK:
            last = _IDENTITY_AUDIENCE_LOGGED.get(key)
            if last is not None:
                if count == last[1]:
                    continue  # nothing new since the last row
                if count > last[1] and now - last[0] < IDENTITY_AUDIENCE_OPS_SECONDS:
                    continue
            if len(_IDENTITY_AUDIENCE_LOGGED) >= 64:
                _IDENTITY_AUDIENCE_LOGGED.clear()
            _IDENTITY_AUDIENCE_LOGGED[key] = (now, count)
        since = count - last[1] if last is not None and count > last[1] else count
        _append_ops_auth_event(
            IDENTITY_AUDIENCE_OPS_EVENT,
            method=f"identity_source:{name}",
            label=f"reason={reason} refused={since}",
        )


def _identity_audience_alert() -> str | None:
    """The /admin/status alert while the identity upstream has recently
    refused this server (403) or answered without the expected audience.
    Names settings and reasons, never the audience value, the secret, the
    URL, a token or a user."""
    recent = [
        (name, reason)
        for name, reason, _count, age in _identity_audience_refusals()
        if age < IDENTITY_AUDIENCE_ALERT_SECONDS
    ]
    if not recent:
        return None
    reasons = {reason for _name, reason in recent}
    url_env = object_identity_sources.IDENTITY_VERIFY_URL_ENV
    audience_env = object_identity_sources.IDENTITY_AUDIENCE_ENV
    see = f"See /admin/ops?kind=auth, event {IDENTITY_AUDIENCE_OPS_EVENT}."
    if object_identity_sources.UPSTREAM_UNAVAILABLE in reasons:
        # The newest problem is an outage (the source keeps only one of the
        # two kinds at a time), so say that and not an older refusal.
        return (
            f"The identity upstream ({url_env}) is unreachable, timing out or answering with "
            f"an error (5xx or another unexpected status), so requests that carry a sign-in "
            f"token are answered 503 until it is back. Check that the service behind "
            f"{url_env} is running and reachable from this server. {see}"
        )
    forbidden = ""
    if object_identity_sources.UPSTREAM_FORBIDDEN in reasons:
        forbidden = (
            f"The identity upstream ({url_env}) is refusing this server's verify requests "
            f"(HTTP 403), so every sign-in through it is refused and those users arrive as "
            f"anonymous. Check that {object_identity_sources.IDENTITY_VERIFY_SECRET_ENV} on this "
            f"server and the upstream's shared secret match (it is sent in the "
            f"{object_identity_sources.VERIFY_SECRET_HEADER} header), and that {audience_env} "
            f"matches the upstream's audience setting (sent in the "
            f"{object_identity_sources.AUDIENCE_HEADER} header)."
        )
        reasons.discard(object_identity_sources.UPSTREAM_FORBIDDEN)
        if not reasons:
            return f"{forbidden} {see}"
    phrases = [
        phrase
        for reason, phrase in (
            (object_identity_sources.NOT_JSON, "with something that is not a JSON object (an HTML page, such as a login page it redirects to, a list, or text that does not parse)"),
            (object_identity_sources.AUDIENCE_MISSING, "without the \"audience\" key"),
            (object_identity_sources.AUDIENCE_MISMATCH, "with an \"audience\" that is not this server's name"),
        )
        if reason in reasons
    ]
    what = ", or ".join(phrases) or "without the expected audience"
    lead = f"{forbidden} It is also answering" if forbidden else (
        f"The identity upstream ({url_env}) is answering"
    )
    return (
        f"{lead} "
        f"{what}, so user sign-ins through it are refused and those users arrive as anonymous. "
        f"Its 200 answer must be a JSON object (Content-Type application/json) that includes \"audience\" set to exactly the value of {audience_env} "
        f"on this server (it is sent to the upstream in the {object_identity_sources.AUDIENCE_HEADER} "
        f"header). Update the upstream, or correct {audience_env} here and restart. "
        f"{see}"
    )


def _registry_refuses(user_id: str | None, asserted_account_id: str | None) -> bool:
    """True when this box's registry refuses a user someone else vouches for
    (an identity source, a trusted-header gateway): the user's row is not
    active, the account their row names is not active, or the account the
    vouching party names has a row here that is not active. The account a
    local user row names also refuses when it has no row or a row that does
    not parse (fail closed, object_identity.member_account); an asserted
    account id with no row here, or a user id with no row, refuses nothing.
    Raises OSError when users.tsv or accounts.tsv
    cannot be read, as user_standing always has."""
    base_dir = _data_dir()
    record = object_identity.user_record(user_id, base_dir=base_dir)
    if record is not None and not record.active:
        return True
    if record is not None:
        # The local row's own account fails closed: no row, or a row that
        # does not parse, refuses (object_identity.member_account).
        try:
            account = object_identity.member_account(user_id, record.account_id, base_dir=base_dir)
        except object_identity.AccountUnusableError as exc:
            _log_account_unusable(exc, "vouched")
            return True
        if account is not None and not account.active:
            return True
    return object_identity.account_refuses(asserted_account_id, base_dir=base_dir)


# (source, user id) -> monotonic time of the last ops row about it. Bounded,
# so a stream of colliding identities can neither grow memory nor crowd the
# login failures the lockout counts out of the ops log's capped window.
IDENTITY_SOURCE_OPS_EVENT_SECONDS = 60.0
_IDENTITY_SOURCE_OPS_SEEN: dict[tuple[str, str, str], float] = {}
_IDENTITY_SOURCE_OPS_LOCK = threading.Lock()
_IDENTITY_SOURCE_OPS_MAX = 1024


def _note_identity_source_event(
    event: str, principal: object_identity_sources.Principal, label: str | None = None
) -> None:
    """One AUTH ops row per (event, source, user id) a minute: the user id and
    source only -- never the token or its hash. Never raises."""
    key = (event, principal.source, principal.user_id)
    now = time.monotonic()
    with _IDENTITY_SOURCE_OPS_LOCK:
        last = _IDENTITY_SOURCE_OPS_SEEN.get(key)
        if last is not None and now - last < IDENTITY_SOURCE_OPS_EVENT_SECONDS:
            return
        if key not in _IDENTITY_SOURCE_OPS_SEEN and len(_IDENTITY_SOURCE_OPS_SEEN) >= _IDENTITY_SOURCE_OPS_MAX:
            _IDENTITY_SOURCE_OPS_SEEN.pop(next(iter(_IDENTITY_SOURCE_OPS_SEEN)))
        _IDENTITY_SOURCE_OPS_SEEN.pop(key, None)
        _IDENTITY_SOURCE_OPS_SEEN[key] = now
    _append_ops_auth_event(
        event,
        user_id=principal.user_id,
        method=f"identity_source:{principal.source}",
        label=label,
    )


def _identity_source_collides(principal: object_identity_sources.Principal) -> bool:
    """True when a local user has this user id and is not linked to this
    source (users.tsv `identity_source`): the upstream would otherwise act as
    that local user -- their u_<id>_ objects, grants and shares. Raises
    OSError when users.tsv cannot be read."""
    record = object_identity.user_record(principal.user_id, base_dir=_data_dir())
    return record is not None and record.identity_source != principal.source


def _subject_for_principal(
    principal: object_identity_sources.Principal,
) -> object_permissions.PermissionSubject | None:
    """The same subject shape a session or trusted-header user gets.

    A user id that names a local user is refused unless that user is linked
    to this source (_identity_source_collides); the refusal is an ops-log
    row. A user id the local registry knows and has disabled is refused,
    exactly as the trusted-header path refuses it: the upstream's say-so
    does not outrank this box's registry. So is one whose local account, or
    the account the upstream names, is disabled here (_registry_refuses).
    """
    if _identity_source_collides(principal):
        _note_identity_source_event("identity_source_collision", principal)
        return None
    if _registry_refuses(principal.user_id, principal.account_id):
        return None
    if principal.dropped_roles:
        # The source's allowlist (DBBASIC_IDENTITY_VERIFY_ALLOWED_ROLES) or
        # the admin strip removed roles the upstream named: say which.
        _note_identity_source_event(
            "identity_source_roles_dropped",
            principal,
            label=("roles=" + ",".join(sorted(principal.dropped_roles)))[:512],
        )
    return _with_shared_records(
        _with_accessible_projects(
            object_permissions.PermissionSubject(
                user_id=principal.user_id,
                account_id=principal.account_id,
                roles=principal.roles,
            )
        )
    )


async def _prewarm_identity_sources(headers: dict[str, str]) -> bool:
    """Resolve an external token off the event loop, before routing.

    `_permission_identity` is synchronous and is called from many async
    handlers; a cache miss there would block the whole loop for up to the
    verify timeout. Running the lookup in a thread here fills the source's
    cache, so the synchronous call that follows is a cache hit. Skipped for
    the admin token, API keys and local sessions so none of those are ever
    forwarded upstream.

    Returns False when a credential was presented that the sources could not
    check (busy, down): the caller answers 503 rather than treating the
    request as anonymous.
    """
    sources = object_identity_sources.configured_sources()
    if not sources:
        return True
    token = _authorization_token(headers)
    if not token:
        return True
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if admin_token and _secret_equals(token, admin_token):
        return True
    if (token.startswith(object_api_keys.TOKEN_PREFIX)
            or object_device_tokens.looks_like_device_token(token)
            or object_replication_keys.looks_like_replication_key(token)
            or _carries_own_secret(headers)):
        return True

    def _warm() -> bool:
        try:
            if _resolve_session_token(token) is not None:
                return True
        except (OSError, ValueError):
            # The session store cannot say whether this token is ours, so
            # it is not sent anywhere; _permission_identity decides (503
            # under enforcement, no credential otherwise).
            return True
        try:
            _identity_source_principal(headers, raise_unavailable=True)
        except object_identity_sources.IdentityUnavailable:
            return False
        return True

    try:
        return await asyncio.to_thread(_warm)
    except Exception:  # noqa: BLE001 -- resolution fails closed anyway
        return True


def _subject_for_user(user_id: str) -> object_permissions.PermissionSubject:
    """Build a permission subject for a user id (used by the API-key auth path,
    which resolves only a user id and must reconstruct the same authority a
    session would). Reads the user's roles/account, then resolves project grants
    exactly like the session path."""
    try:
        user = object_identity.get_user(user_id, base_dir=_data_dir())
    except (object_identity.UserNotFoundError, OSError, ValueError):
        user = None
    if user is None:
        subject = object_permissions.PermissionSubject(user_id=user_id)
    else:
        subject = object_permissions.PermissionSubject(
            user_id=user_id,
            account_id=user.get("account_id"),
            roles=tuple(user.get("roles") or ()),
            subscriptions=tuple(user.get("subscriptions") or ()),
        )
    return _with_shared_records(_with_accessible_projects(subject))


def _permission_identity(
    headers: dict[str, str],
) -> tuple[object_permissions.PermissionSubject, str]:
    subject, auth_method, _device_name = _permission_identity_and_device(headers)
    return subject, auth_method


def _permission_identity_and_device(
    headers: dict[str, str],
) -> tuple[object_permissions.PermissionSubject, str, str | None]:
    """_permission_identity, plus the DNS name a device token vouches for
    (None for every other caller)."""
    token = _authorization_token(headers)
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if token and admin_token and _secret_equals(token, admin_token):
        return object_permissions.PermissionSubject(user_id="admin", roles=("admin",)), "admin_token", None

    # A device token (ddt_, Bearer or Basic password). Prefix-routed like
    # dbk_, and to nothing else: never a session lookup, never forwarded to
    # an identity source, never anonymous. A good one is exactly anonymous
    # rights (no user, no roles, no account); the name it was issued for
    # reaches objects as _identity.device.name. A bad one raises
    # DeviceTokenRefused (401) and the store unreadable IdentityStoreUnavailable
    # (503), enforced or not.
    if object_device_tokens.looks_like_device_token(token):
        checked = _REQUEST_DEVICE.get()
        if checked is not None and _secret_equals(token, checked[0]):
            name = checked[1]
        else:
            name = _device_token_name(token)
        return object_permissions.PermissionSubject.anonymous(), "device_token", name

    # A replication key (drk_) confers no subject at all, not even the
    # anonymous one: anything that asks who a drk_ caller is gets the 401.
    # (_handle_http refuses it on every non-replication route before this
    # can be reached; this is the second line.)
    if object_replication_keys.looks_like_replication_key(token):
        raise ReplicationKeyRefused(401)

    subject, auth_method = _permission_identity_other(headers, token)
    return subject, auth_method, None


def _permission_identity_other(
    headers: dict[str, str],
    token: str | None,
) -> tuple[object_permissions.PermissionSubject, str]:
    """Every credential that is neither the admin token nor a device token."""
    # A durable per-user API key (Authorization: Bearer dbk_...). Prefix-routed
    # so a session token never reaches this path and vice versa. Resolves to the
    # owning user's full authority (roles/account/project grants).
    if token and token.startswith(object_api_keys.TOKEN_PREFIX):
        try:
            api_user_id = _resolve_api_key_user(token)
        except (OSError, ValueError) as exc:
            _identity_store_failed(exc)
            raise
        if api_user_id:
            return _subject_for_user(api_user_id), "api_key"

    cookie_token = None if token else _session_cookie_token(headers)
    session_token = token or cookie_token
    session_store_failed = False
    if session_token:
        try:
            session = _resolve_session_token(session_token)
        except (OSError, ValueError) as exc:
            _identity_store_failed(exc)
            session = None
            session_store_failed = True
        if session is not None:
            subject = _with_shared_records(_with_accessible_projects(session.subject()))
            return subject, "session_cookie" if cookie_token else "session_token"

    # A token no local credential recognised: ask the configured identity
    # sources (object_identity_sources), e.g. a DRF app's verify endpoint.
    # Only the Authorization header is ever forwarded -- never a cookie --
    # and only after every local credential has declined it, so our own
    # session tokens and API keys never leave the box. A session store that
    # could not be read has declined nothing.
    if token and not session_store_failed:
        principal = _identity_source_principal(headers)
        if principal is not None:
            try:
                subject = _subject_for_principal(principal)
            except (OSError, ValueError) as exc:
                _identity_store_failed(exc)
                raise
            if subject is not None:
                return subject, f"identity_source:{principal.source}"

    if not _env_enabled(PERMISSION_TRUST_HEADERS_ENV):
        return object_permissions.PermissionSubject.anonymous(), "anonymous"

    user_id = _optional_header_text(headers, "x-dbbasic-user-id")
    account_id = _optional_header_text(headers, "x-dbbasic-account-id")
    # A gateway may assert any user id, including one this registry knows and
    # has disabled, or one in (or an account) this registry has disabled. The
    # gateway's say-so does not outrank the registry's.
    try:
        refused = _registry_refuses(user_id, account_id)
    except (OSError, ValueError) as exc:
        _identity_store_failed(exc)
        raise
    if refused:
        return object_permissions.PermissionSubject.anonymous(), "anonymous"
    subject = _with_shared_records(
        _with_accessible_projects(
            object_permissions.PermissionSubject(
                user_id=user_id,
                account_id=account_id,
                roles=_csv_header(headers.get("x-dbbasic-roles", "")),
                subscriptions=_csv_header(headers.get("x-dbbasic-subscriptions", "")),
            )
        )
    )
    method = "trusted_headers" if _trusted_identity_headers_present(headers) else "anonymous"
    return subject, method


PROJECT_ACCESS_COLLECTION = object_access.PROJECT_ACCESS_COLLECTION
PROJECTS_COLLECTION = object_access.PROJECTS_COLLECTION
RECORD_SHARES_COLLECTION = object_access.RECORD_SHARES_COLLECTION


def _with_accessible_projects(
    subject: object_permissions.PermissionSubject,
) -> object_permissions.PermissionSubject:
    """Resolve the subject's project grants and ownership before checks run:
    object_access.with_accessible_projects over this box's data dir, the one
    implementation Access uses too, so an object asks exactly what this
    server answers."""
    return object_access.with_accessible_projects(subject, base_dir=_data_dir())


def _with_shared_records(
    subject: object_permissions.PermissionSubject,
) -> object_permissions.PermissionSubject:
    """Resolve the subject's per-collection record shares before checks run:
    object_access.with_shared_records over this box's data dir."""
    return object_access.with_shared_records(subject, base_dir=_data_dir())


def _read_records_or_empty(collection: str) -> list[dict[str, str]]:
    try:
        return object_records.read_collection_records(collection, base_dir=_data_dir())
    except (
        object_collections.CollectionNotFoundError,
        object_collections.InvalidCollectionNameError,
        OSError,
        ValueError,
    ):
        return []


def _signed_in_user_id(headers: dict[str, str]) -> str | None:
    """The user a request acts as when it is signed in as a person: a session
    (cookie or token) or one of their API keys. None for the admin token (an
    operator, who may set owner_id deliberately), trusted headers, or nobody."""
    session = _current_identity_session(headers)
    if session is not None and session.user_id:
        return session.user_id
    token = _authorization_token(headers)
    if object_device_tokens.looks_like_device_token(token):
        return None  # a device is nobody
    if object_replication_keys.looks_like_replication_key(token):
        return None  # so is a replication key
    if token and token.startswith(object_api_keys.TOKEN_PREFIX):
        return _resolve_api_key_user(token) or None
    if token and not _request_is_operator(headers):
        try:
            _resolve_session_token(token)
        except (OSError, ValueError):
            return None  # cannot rule out a local session: never forwarded
        principal = _identity_source_principal(headers)
        if principal is not None and _subject_for_principal(principal) is not None:
            return principal.user_id
    return None


def _current_identity_session(headers: dict[str, str]) -> object_identity.IdentitySession | None:
    token = _authorization_token(headers) or _session_cookie_token(headers)
    if not token:
        return None

    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if admin_token and _secret_equals(token, admin_token):
        return None

    try:
        return _resolve_session_token(token)
    except (OSError, ValueError, AccountUnusable):
        # AccountUnusable: refused here (no session); the request's
        # permission subject (_permission_identity) is what answers 403.
        return None


def _parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Split a `cookie:` request header into name -> value.

    First occurrence wins, matching the single-cookie lookup this replaced:
    a duplicated name is either a browser sending both a host-scoped and a
    domain-scoped cookie or somebody trying to shadow one, and taking the
    first is the stable, non-surprising reading in either case.
    """
    cookies: dict[str, str] = {}
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name and value:
            cookies.setdefault(name, value)
    return cookies


def _session_cookie_token(headers: dict[str, str]) -> str | None:
    return _parse_cookie_header(headers.get("cookie", "")).get(SESSION_COOKIE_NAME) or None


def _object_visible_cookies(headers: dict[str, str]) -> dict[str, str]:
    """The cookies a routed object may see: everything EXCEPT the session
    and the analytics visitor token.

    A page object has a real need for its own cookies -- a basket token, a
    display preference -- and no way to read them otherwise. It has no need
    at all for `dbbasic_session`, which is not data but an authentication
    CAPABILITY: anyone holding that string is the signed-in user. Handing it
    to every object a package installs would make each public page a place
    where a stranger's session can be read and posted somewhere else, and
    the shopper who lost their account would have done nothing but visit a
    shop. Same reasoning that keeps `cookie` and `authorization` out of
    _WEBHOOK_HEADER_SAFELIST: app state travels, the credential does not.

    `dbbasic_visitor` is withheld for a different reason and just as
    firmly. It is not a credential -- it is an opaque analytics thread,
    and it is worth nothing to the object that would read it, because the
    server already stamps it into `page_views` itself. What an object
    COULD do with it is the problem: write it next to a `user_id` in some
    collection of its own, which is the join docs/analytics.md's cookie
    rule 4 forbids, performed by a package the operator installed rather
    than by anything in this repo. A token nobody but the capture hook
    can see cannot be joined to anything.
    """
    cookies = _parse_cookie_header(headers.get("cookie", ""))
    cookies.pop(SESSION_COOKIE_NAME, None)
    cookies.pop(object_analytics.VISITOR_COOKIE_NAME, None)
    return cookies


def _cookie_request_origin_allowed(headers: dict[str, str]) -> bool:
    source = headers.get("origin", "").strip() or headers.get("referer", "").strip()
    if not source:
        return True
    host = headers.get("host", "").strip().lower()
    if not host:
        return False
    return (urllib.parse.urlsplit(source).netloc or "").lower() == host


def _trusted_identity_headers_present(headers: dict[str, str]) -> bool:
    return any(
        _optional_header_text(headers, name) is not None
        for name in (
            "x-dbbasic-user-id",
            "x-dbbasic-account-id",
            "x-dbbasic-roles",
            "x-dbbasic-subscriptions",
        )
    )


def _optional_header_text(headers: dict[str, str], name: str) -> str | None:
    value = headers.get(name, "").strip()
    return value or None


def _csv_header(value: str) -> tuple[str, ...]:
    values = []
    seen = set()
    for item in value.split(","):
        normalized = item.strip()
        if normalized and normalized not in seen:
            values.append(normalized)
            seen.add(normalized)
    return tuple(values)


def _append_permission_audit_entry(
    *,
    action: str,
    object_id: str | None,
    collection: str | None,
    method: str,
    subject: object_permissions.PermissionSubject,
    enforced: bool,
    decision: object_permissions.PermissionDecision | None = None,
    error: str | None = None,
) -> None:
    if not _permission_audit_enabled():
        return

    entry: dict[str, Any] = {
        "timestamp": _utc_timestamp(),
        "correlation_id": object_correlation.current_correlation_id(),
        "method": method,
        "object_id": object_id,
        "collection": collection,
        "action": action,
        "subject": _permission_subject_payload(subject),
        "enforced": enforced,
        "enforcement_requested": _permission_enforcement_requested(),
    }
    if decision is not None:
        entry["decision"] = object_permissions.decision_to_dict(decision)
    if error is not None:
        entry["error"] = error

    try:
        object_permission_audit.append_permission_audit(entry, base_dir=_data_dir())
    except (OSError, ValueError):
        pass


def _permission_subject_payload(subject: object_permissions.PermissionSubject) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "user_id": subject.user_id,
        "account_id": subject.account_id,
        "roles": list(subject.roles),
        "subscriptions": list(subject.subscriptions),
        "authenticated": subject.is_authenticated,
    }
    if subject.project_ids:
        payload["project_ids"] = list(subject.project_ids)
    if subject.owned_project_ids:
        payload["owned_project_ids"] = list(subject.owned_project_ids)
    if subject.writable_project_ids:
        payload["writable_project_ids"] = list(subject.writable_project_ids)
    return payload


def _record_change_actor(headers: dict[str, str]) -> str:
    subject = _permission_subject(headers)
    if subject.user_id:
        return subject.user_id
    if subject.account_id:
        return f"account:{subject.account_id}"
    if subject.roles:
        return ",".join(subject.roles)
    return "api"


def _record_change_for_publish(collection: str, record_id: str) -> dict[str, Any] | None:
    """Re-read the change object_records just durably appended, for publish.

    object_records.create/update/delete_collection_record already emit the
    attributed change record as part of the write itself (universal
    attribution -- see object_record_changes). The HTTP handlers still want
    the real persisted change_id/timestamp/changed_fields for realtime and
    event-bus fan-out, so this fetches the newest entry back rather than
    emitting a second, separate change. Best-effort: a read failure here
    only costs the realtime/event-bus publish, not the write or its log
    entry, which are already safely on disk.
    """
    # Newest-first lookup, not list_record_changes(): that parses the entire
    # (uncapped) change log to return one row, on every write.
    try:
        return object_record_changes.latest_record_change(
            collection, record_id, base_dir=_data_dir()
        )
    except (OSError, ValueError):
        return None


def _publish_record_change_event(
    change: dict[str, Any], record: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    action = str(change.get("action", ""))
    event_type = RECORD_EVENT_TYPES.get(action)
    if event_type is None:
        return None

    collection = str(change.get("collection") or "")
    record_id = str(change.get("record_id") or "")

    # Live push overlay (independent of the durable log's on/off flag).
    _realtime_publish(collection, record_id, action, record)

    # HANDLES-declared event handler objects (Phase 5a; see
    # docs/event-hooks-decisions.md). Post-commit, best-effort, gated off by
    # default: fully guarded internally so it can never raise into the
    # write path.
    _dispatch_event_handlers(collection, record_id, action, record)

    if not _record_events_enabled():
        return None

    payload = {
        "change_id": change.get("change_id"),
        "collection": change.get("collection"),
        "record_id": change.get("record_id"),
        "action": change.get("action"),
        "actor": change.get("actor"),
        "timestamp": change.get("timestamp"),
        "changed_fields": change.get("changed_fields", []),
    }

    try:
        return object_events.publish_event(
            event_type,
            payload=payload,
            source="record_changes",
            actor=str(change.get("actor") or "api"),
            base_dir=_data_dir(),
            keep_count=_event_keep_count(),
            keep_seconds=_event_keep_seconds(),
        )
    except (OSError, ValueError):
        return None


def _dispatch_event_handlers(
    collection: str, record_id: str, action: str, record: dict[str, Any] | None
) -> None:
    """Fire HANDLES-declared handler objects for a committed record write.

    Post-commit, best-effort, system-objects-only (Phase 5a; see
    docs/event-hooks-decisions.md). One bad handler can never affect the
    write or any other handler: every failure mode here is caught and
    logged, never raised. Dispatch is synchronous in-process for v1; async
    dispatch is a future optimization.
    """
    try:
        if not object_handlers.handlers_enabled():
            return

        event = object_handlers.event_name(collection, action)
        if event is None:
            return

        if object_handlers.current_depth() >= object_handlers.MAX_DISPATCH_DEPTH:
            try:
                object_logs.append_object_log(
                    "object_handlers",
                    "WARNING",
                    f"Event dispatch depth limit reached for {event}; skipping handlers",
                    base_dir=_data_dir(),
                )
            except Exception:
                pass
            return

        handler_ids = object_handlers.get_handlers(event, get_object_roots())
        if not handler_ids:
            return

        # Signal-shaped payload, same posture as /ws: no full record body by
        # default. A handler that needs the record fetches it via the
        # record API using collection/record_id.
        event_payload = {
            "event": event,
            "collection": collection,
            "record_id": record_id,
            "action": action,
        }

        for handler_id in handler_ids:
            try:
                with object_handlers.dispatch_guard():
                    request = object_execution.ObjectExecutionRequest(
                        object_id=handler_id,
                        method="EVENT",
                        payload=event_payload,
                        correlation_id=object_correlation.current_correlation_id(),
                    )
                    result = object_execution.execute_object(_runtime, request)
                    _append_execution_log(result)
                    if not result.ok:
                        _append_ops_execution_error(handler_id, "EVENT", result, {})
            except Exception:
                # One bad handler must never affect the write or its peers.
                continue
    except Exception:
        return


def _record_events_enabled() -> bool:
    value = os.environ.get(RECORD_EVENTS_ENV)
    if value is None:
        return True
    return value.strip().lower() in TRUE_VALUES


def _filtering_enabled() -> bool:
    value = os.environ.get(FILTERING_ENABLED_ENV)
    if value is None:
        return True
    return value.strip().lower() in TRUE_VALUES


def _concurrency_enabled() -> bool:
    """63: whether the If-Match/expected_rev precondition is enforced.
    Default on; off means the precondition is ignored (never a 409) and
    writes are last-write-wins, per the spec's Degradation section.
    """
    value = os.environ.get(CONCURRENCY_ENABLED_ENV)
    if value is None:
        return True
    return value.strip().lower() in TRUE_VALUES


_FILTERING_DISABLED_LOGGED = False


def _note_filtering_disabled_once() -> None:
    """Log once (not per-request) that filter params are being ignored
    because FILTERING_ENABLED_ENV is off -- 58's Degradation section asks
    for this so an operator who flipped the flag can find out why filters
    stopped narrowing results, without a log line on every list request.
    """
    global _FILTERING_DISABLED_LOGGED
    if _FILTERING_DISABLED_LOGGED:
        return
    _FILTERING_DISABLED_LOGGED = True
    print(
        f"[dbbasic] Filtering is disabled ({FILTERING_ENABLED_ENV}=false); "
        f"field-filter query params are being ignored.",
        file=sys.stderr,
    )


def _event_keep_count() -> int | None:
    value = _env_int(EVENT_KEEP_COUNT_ENV, object_events.DEFAULT_EVENT_KEEP_COUNT)
    if value <= 0:
        return None
    return min(value, object_events.MAX_EVENT_KEEP_COUNT)


def _event_keep_seconds() -> int | None:
    value = _env_int(EVENT_KEEP_SECONDS_ENV, object_events.DEFAULT_EVENT_KEEP_SECONDS)
    if value <= 0:
        return None
    return value


def _event_retention_query_int(
    query: dict[str, str],
    key: str,
    *,
    default: int | None,
    maximum: int | None = None,
) -> int | None:
    if key not in query:
        return default
    value = _query_int(query, key, default=0, minimum=0, maximum=maximum)
    return value or None


async def _send_unenforced_gate_error(
    send, headers: dict[str, str], missing_token_message: str
) -> bool:
    """The "off" mode admin gate, for a request that is not enforced. Sends the
    refusal and returns True when the caller may not pass.

    Audit mode must serve exactly what "off" serves. The handlers below used
    to take the permission-check branch whenever checks were on (audit or
    enforced) and the admin gate only when they were off, so turning the
    audit LOG on removed the admin gate from collection reads, record detail,
    search and user files, and served every row to anyone. They now write
    the audit entry and then apply this gate when the decision is not
    enforced.
    """
    gate_error = _admin_token_gate_error(headers, missing_token_message)
    if gate_error is None:
        return False
    status, message = gate_error
    await _send_json(send, {"status": "error", "error": message}, status=status)
    return True


def _admin_token_gate_error(
    headers: dict[str, str],
    missing_token_message: str,
) -> tuple[int, str] | None:
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    session_admin_gates = _env_enabled(SESSION_ADMIN_GATES_ENV)
    if not admin_token and not session_admin_gates:
        return (403, missing_token_message)

    request_token = _authorization_token(headers)
    if request_token is None:
        # Browser pages authenticate with the session cookie. Only the
        # session-admin path accepts it; the raw admin token never does.
        if session_admin_gates:
            cookie_token = _session_cookie_token(headers)
            if cookie_token is not None and _admin_session_authorized(cookie_token):
                return None
        return (401, "Unauthorized")

    if admin_token and _secret_equals(request_token, admin_token):
        return None

    if session_admin_gates and _admin_session_authorized(request_token):
        return None

    return (401, "Unauthorized")


def _admin_session_authorized(token: str) -> bool:
    try:
        session = _resolve_session_token(token)
    except (OSError, ValueError, AccountUnusable):
        return False
    if session is None:
        return False

    try:
        policy = object_permission_store.load_policy(_data_dir())
    except (OSError, ValueError):
        # The policy says which roles are admin. Falling back to the default
        # (admin, superuser) let a session whose identity roles say "admin"
        # through every admin gate while the real policy could not be read,
        # even when it names other admin roles. Only the admin TOKEN acts then.
        return False

    return object_permissions.subject_has_admin_role(session.subject(), policy)


def _session_login_gate_error(headers: dict[str, str]) -> tuple[int, str] | None:
    if not _env_enabled(SESSION_LOGIN_ENV):
        return (403, f"Session login is disabled. Set {SESSION_LOGIN_ENV}=true.")

    login_token = os.environ.get(SESSION_LOGIN_TOKEN_ENV, "")
    if not login_token:
        return (403, f"Session login token is not configured. Set {SESSION_LOGIN_TOKEN_ENV}.")

    request_token = _authorization_token(headers)
    if request_token is None or not _secret_equals(request_token, login_token):
        return (401, "Unauthorized")

    return None


def _is_sensitive_get(query: dict[str, str]) -> bool:
    if "version" in query:
        return True
    if "file" in query:
        return True

    return any(query.get(flag) == "true" for flag in SENSITIVE_GET_FLAGS)


def _authorization_token(headers: dict[str, str]) -> str | None:
    authorization = headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "basic":
        # Only a device token is read from Basic (dyndns2 clients send the
        # secret as the password); any other Basic credential is not a token
        # here, as before (WebDAV reads its own, _webdav_identity).
        return _basic_device_token(token)
    if scheme.lower() not in {"token", "bearer"} or not token:
        return None
    return token


def _basic_device_token(value: str) -> str | None:
    """The password of an HTTP Basic credential when it is a device token
    (the user name is ignored), else None."""
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    password = decoded.partition(":")[2]
    if not object_device_tokens.looks_like_device_token(password):
        return None
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "")
    if admin_token and _secret_equals(password, admin_token):
        # A Basic password is never the admin token, even one that looks
        # like a device token: Basic goes to the device check only.
        return None
    return password


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in TRUE_VALUES


def _version_manager() -> object_versions.VersionManager:
    return object_versions.VersionManager(_data_dir())


def _schema_version_manager() -> object_schema_versions.SchemaVersionManager:
    return object_schema_versions.SchemaVersionManager(_data_dir())


def _data_dir() -> str:
    return os.environ.get(DATA_DIR_ENV, object_versions.DEFAULT_DATA_DIR)


def _packages_dir() -> str:
    return os.environ.get(PACKAGES_DIR_ENV, object_packages.PACKAGES_DIR)


def _private_packages_dir() -> str:
    # Default to a SIBLING of the active packages dir, not a fixed cwd-relative
    # path: this way overriding DBBASIC_PACKAGES_DIR (e.g. a hermetic test)
    # isolates the private overlay too, while a normal deploy (packages/ +
    # packages-private/ side by side) still finds it.
    explicit = os.environ.get(PRIVATE_PACKAGES_DIR_ENV)
    if explicit:
        return explicit
    return str(Path(_packages_dir()).parent / DEFAULT_PRIVATE_PACKAGES_DIR)


def _package_roots() -> list[str]:
    """Package source roots, highest precedence first. The private overlay
    (closed-source packages, gitignored -- see packages-private/README.md)
    is searched ahead of the open-core `packages/` dir, so a private package
    shadows an open one that shares its id. The private root is included only
    when it actually exists, so an open-only checkout behaves exactly as
    before."""
    roots: list[str] = []
    private = _private_packages_dir()
    if private and Path(private).is_dir():
        roots.append(private)
    roots.append(_packages_dir())
    return roots


def _root_for_package(package_id: str) -> str:
    """The root a specific package id resolves from (private overlay wins).
    Falls back to the open packages dir when neither root has it, so the
    caller still gets the normal PackageNotFoundError from downstream."""
    for root in _package_roots():
        if (Path(root) / package_id / object_packages.MANIFEST_FILE).is_file():
            return root
    return _packages_dir()


def _list_all_packages() -> list[dict[str, Any]]:
    """Package summaries merged across every root, private overlay first so a
    private package shadows an open one with the same id."""
    seen: dict[str, dict[str, Any]] = {}
    for root in _package_roots():
        for package in object_packages.list_packages(root=root):
            seen.setdefault(str(package["id"]), package)
    return list(seen.values())


def _primary_objects_dir() -> str:
    return str(get_object_roots()[0])


def _max_concurrent_requests() -> int:
    return _env_int(MAX_CONCURRENT_REQUESTS_ENV, DEFAULT_MAX_CONCURRENT_REQUESTS)


def _max_concurrent_executions_per_user() -> int:
    """0 disables; unset or garbage gives the default (3)."""
    raw = os.environ.get(MAX_CONCURRENT_EXECUTIONS_PER_USER_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_CONCURRENT_EXECUTIONS_PER_USER
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_MAX_CONCURRENT_EXECUTIONS_PER_USER


def _max_concurrent_executions() -> int:
    return _env_int(MAX_CONCURRENT_EXECUTIONS_ENV, DEFAULT_MAX_CONCURRENT_EXECUTIONS)


def _max_request_bytes() -> int:
    max_bytes = _env_int(MAX_REQUEST_BYTES_ENV, DEFAULT_MAX_REQUEST_BYTES)
    if max_bytes < 0:
        return DEFAULT_MAX_REQUEST_BYTES
    return max_bytes


def _max_object_file_bytes() -> int:
    max_bytes = _env_int(MAX_OBJECT_FILE_BYTES_ENV, DEFAULT_MAX_OBJECT_FILE_BYTES)
    if max_bytes < 0:
        return DEFAULT_MAX_OBJECT_FILE_BYTES
    return max_bytes


def _rate_limit_requests() -> int:
    requests = _env_int(RATE_LIMIT_REQUESTS_ENV, DEFAULT_RATE_LIMIT_REQUESTS)
    if requests < 0:
        return DEFAULT_RATE_LIMIT_REQUESTS
    return requests


def _rate_limit_window_seconds() -> int:
    seconds = _env_int(RATE_LIMIT_WINDOW_SECONDS_ENV, DEFAULT_RATE_LIMIT_WINDOW_SECONDS)
    if seconds <= 0:
        return DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    return seconds


def _object_timeout_seconds() -> float:
    seconds = _env_float(OBJECT_TIMEOUT_SECONDS_ENV, DEFAULT_OBJECT_TIMEOUT_SECONDS)
    if seconds < 0:
        return DEFAULT_OBJECT_TIMEOUT_SECONDS
    return seconds


def _object_runs_in_process(object_id: str) -> bool:
    return object_id in _trusted_in_process_object_ids()


def _trusted_in_process_object_ids() -> frozenset[str]:
    value = os.environ.get(TRUSTED_IN_PROCESS_OBJECTS_ENV, "")
    return frozenset(part.strip() for part in value.split(",") if part.strip())


def _worker_pool_size() -> int:
    size = _env_int(object_worker_pool.WORKER_POOL_SIZE_ENV, 0)
    return size if size > 0 else 0


async def _get_worker_pool() -> object_worker_pool.WorkerPool | None:
    """Return the shared warm-worker pool, lazily creating/resizing it.

    Disabled (size <= 0) is the default: returns None and the caller falls
    back to the existing spawn-per-request path. Reads the size fresh on
    every call so tests (and, in principle, an operator) can flip the
    feature by env var without a process restart; a pool already running at
    a different size is shut down and replaced.
    """
    global _worker_pool, _worker_pool_size_used

    size = _worker_pool_size()
    if size <= 0:
        if _worker_pool is not None:
            async with _worker_pool_lock:
                stale = _worker_pool
                _worker_pool = None
                _worker_pool_size_used = 0
            if stale is not None:
                await stale.shutdown()
        return None

    async with _worker_pool_lock:
        if _worker_pool is None or _worker_pool_size_used != size:
            stale = _worker_pool
            _worker_pool = object_worker_pool.WorkerPool(size=size)
            _worker_pool_size_used = size
        else:
            stale = None
        pool = _worker_pool

    if stale is not None:
        await stale.shutdown()
    return pool


async def _shutdown_worker_pool() -> None:
    global _worker_pool, _worker_pool_size_used

    async with _worker_pool_lock:
        pool = _worker_pool
        _worker_pool = None
        _worker_pool_size_used = 0

    if pool is not None:
        await pool.shutdown()
    object_sandbox.shutdown()  # pre-started user-code spares


def _rate_limit_dir() -> str:
    return os.path.join(_data_dir(), "ratelimit")


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default

    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    if not value:
        return default

    try:
        return float(value)
    except ValueError:
        return default


def _content_length(headers: dict[str, str]) -> int | None:
    value = headers.get("content-length")
    if value is None:
        return None

    try:
        length = int(value)
    except ValueError:
        return None

    if length < 0:
        return None

    return length


async def _read_body(receive, *, headers: dict[str, str], max_bytes: int | None = None) -> bytes:
    if max_bytes is None:
        max_bytes = _max_request_bytes()
    content_length = _content_length(headers)
    if content_length is not None and content_length > max_bytes:
        raise RequestBodyTooLargeError(max_bytes=max_bytes, actual_bytes=content_length)

    body_parts = []
    body_size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return b"".join(body_parts)
        if message["type"] != "http.request":
            continue

        chunk = message.get("body", b"")
        body_size += len(chunk)
        if body_size > max_bytes:
            raise RequestBodyTooLargeError(max_bytes=max_bytes, actual_bytes=body_size)

        body_parts.append(chunk)
        if not message.get("more_body", False):
            return b"".join(body_parts)


async def _send_request_too_large(send, error: RequestBodyTooLargeError) -> None:
    await _send_json(
        send,
        {
            "status": "error",
            "error": str(error),
            "max_bytes": error.max_bytes,
        },
        status=413,
    )


async def _send_capacity_error(send, *, limit_name: str, max_concurrent: int) -> None:
    await _send_json(
        send,
        {
            "status": "error",
            "error": "Server is busy",
            "limit": limit_name,
            "max_concurrent": max_concurrent,
        },
        status=503,
    )


async def _send_rate_limit_error(
    send,
    result: object_rate_limit.RateLimitResult,
) -> None:
    await _send_json(
        send,
        {
            "status": "error",
            "error": "Rate limit exceeded",
            "retry_after": result.retry_after,
            "limit": result.limit,
            "window_seconds": result.window_seconds,
        },
        status=429,
        headers=[("retry-after", str(result.retry_after))],
    )


async def _send_json(
    send,
    payload: Any,
    status: int = 200,
    headers: list[tuple[str, str]] | None = None,
) -> None:
    body = json.dumps(payload).encode("utf-8")
    response_headers = [("content-type", "application/json; charset=utf-8")]
    if headers:
        response_headers.extend(headers)
    await _send_response(
        send,
        status=status,
        headers=response_headers,
        body=body,
    )


class _UnencodableObjectResult(Exception):
    """An object's JSON answer holds a value JSON cannot (bytes, a set)."""

    def __init__(self, message: str, type_name: str) -> None:
        super().__init__(message)
        self.type_name = type_name


def _object_json_body(payload: Any) -> bytes:
    try:
        return json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        message, type_name = object_execution.unencodable_result_message(payload, exc)
        raise _UnencodableObjectResult(message, type_name) from exc


def _normalize_object_response(payload: Any) -> tuple[int, list[tuple[str, str]], bytes]:
    if _is_response_tuple(payload):
        status, headers, body = payload
        return _normalize_status(status), _normalize_headers(headers), _normalize_body(body)

    if isinstance(payload, dict) and payload.get("content_type"):
        status = payload.get("status_code", payload.get("http_status", payload.get("status", 200)))
        headers = [("content-type", str(payload["content_type"]))]
        headers.extend(_html_cache_headers(str(payload["content_type"])))
        headers.extend(_object_set_cookie_headers(payload))
        return _normalize_status(status), headers, _normalize_body(payload.get("body", b""))

    if isinstance(payload, str):
        return 200, [("content-type", "text/html; charset=utf-8"),
                     ("cache-control", "no-store")], payload.encode("utf-8")

    if isinstance(payload, bytes):
        return 200, [("content-type", "application/octet-stream")], payload

    # A JSON-returning object may set the HTTP status too. Until now only
    # the content_type branch honored it, so an action answering
    # {"status": 409, "error": ...} was delivered as HTTP 200 with the
    # refusal hidden in the body -- invisible to any client that checks
    # the status line, and actively harmful for webhooks, where a
    # provider's retry logic reads nothing else (a signature failure
    # answered 200 is a forgery silently accepted forever).
    #
    # Only an INTEGER in HTTP range counts: collections legitimately carry
    # a `status` field of their own ("active", "posted", "draft"), and a
    # record echoed back must never be mistaken for a status line.
    if isinstance(payload, dict):
        for key in ("status_code", "http_status", "status"):
            candidate = payload.get(key)
            if isinstance(candidate, bool) or not isinstance(candidate, int):
                continue
            if 100 <= candidate <= 599:
                body = _object_json_body(payload)
                return candidate, [("content-type", "application/json; charset=utf-8")], body

    body = _object_json_body(payload)
    return 200, [("content-type", "application/json; charset=utf-8")], body


def _html_cache_headers(content_type: str) -> list[tuple[str, str]]:
    """no-store for object-served HTML pages; nothing for anything else.

    These pages are rendered per request -- the inline script IS the
    application -- and they shipped with no cache headers at all, which
    left the browser's heuristic cache in charge. Safari's heuristics bit
    for real: a fix deployed to /talk, verified live with curl, and an
    iPad kept reproducing the old bug because it was running the old
    page. "Did you deploy?" should never be a question the cache gets to
    answer.

    Deliberately HTML-only. The generative widgets (/style, /list, /form)
    are separate objects with their own content types, and turning off
    caching for every asset on every page view is a heavier performance
    decision than this bug justifies -- the observed failure class is a
    stale page with stale inline script, so that is what is fixed. An
    object that takes full header control (the tuple form) is respected
    and untouched.
    """
    if content_type.split(";")[0].strip().lower() == "text/html":
        return [("cache-control", "no-store")]
    return []


def _object_set_cookie_headers(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """The one response header an object may set: `set_cookie` (a string).

    A SAFELIST OF ONE, and deliberately so. A page object has a legitimate
    need to remember something about this visitor across requests, and no
    other way to do it. It has no legitimate need to set `location`,
    `access-control-allow-origin`, `content-security-policy` or
    `cache-control` -- those are the SERVER's security posture, and a
    general headers passthrough would hand every installed package the
    ability to rewrite it. Widening this is a conscious act, not a default.

    Cookie *attributes* are the object's business (Path, HttpOnly,
    SameSite, Max-Age); the server only refuses a value that would break
    out of the header itself.
    """
    value = payload.get("set_cookie")
    if not isinstance(value, str) or not value.strip():
        return []
    if "\r" in value or "\n" in value:
        # Response splitting: a newline lets the object append headers of its
        # own -- or a whole second response -- to the wire. Dropped rather
        # than raised: the page still renders, it just does not get a cookie.
        return []
    return [("set-cookie", value)]


async def _send_response(
    send,
    *,
    status: int,
    headers: list[tuple[str, str]],
    body: bytes,
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(name.encode("latin-1"), value.encode("latin-1")) for name, value in headers],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _is_response_tuple(payload: Any) -> bool:
    return isinstance(payload, tuple) and len(payload) == 3


def _normalize_status(status: Any) -> int:
    if isinstance(status, bool):
        return 200

    try:
        value = int(status)
    except (TypeError, ValueError):
        return 200

    if value < 100 or value > 599:
        return 200

    return value


def _normalize_headers(headers: Any) -> list[tuple[str, str]]:
    if headers is None:
        return []

    if isinstance(headers, dict):
        header_items = headers.items()
    elif isinstance(headers, (list, tuple)):
        header_items = headers
    else:
        return []

    normalized = []
    for item in header_items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        name, value = item
        header_name = _header_text(name).lower()
        if header_name:
            normalized.append((header_name, _header_text(value)))
    return normalized


def _header_text(value: Any) -> str:
    if isinstance(value, bytes):
        text = value.decode("latin-1")
    else:
        text = str(value)
    return text.replace("\r", "").replace("\n", "")


def _download_filename(filename: str) -> str:
    name = filename.rsplit("/", 1)[-1]
    return name.replace("\\", "_").replace('"', "_") or "download"


def _normalize_body(body: Any) -> bytes:
    if body is None:
        return b""

    if isinstance(body, bytes):
        return body

    if isinstance(body, str):
        return body.encode("utf-8")

    if isinstance(body, (list, tuple)):
        parts = []
        for part in body:
            parts.append(_normalize_body(part))
        return b"".join(parts)

    return str(body).encode("utf-8")


async def _send_execution_error(
    send,
    result: object_execution.ObjectExecutionResult,
) -> None:
    error = result.error
    error_message = "Object execution failed"
    status = 500

    if error is not None:
        error_message = error.message
        if error.type == "ObjectNotFoundError":
            status = 404
        elif error.type == MethodNotSupportedError.__name__:
            status = 405
        elif error.type == object_execution.TIMEOUT_ERROR_TYPE:
            status = 504
        elif error.type == object_sandbox.ISOLATION_ERROR_TYPE:
            status = 503

    prefix = "Execution failed: "
    if status == 404:
        prefix = ""

    await _send_json(
        send,
        {
            "status": "error",
            "error": f"{prefix}{error_message}",
            "correlation_id": result.correlation_id,
        },
        status=status,
    )


def _note_build_once() -> None:
    """Boot line: the version and the commit it was built from."""
    print(f"[dbbasic] Version {_package_version()} (build {_build_commit() or 'unknown'})",
          file=sys.stderr)


_ANALYTICS_POSTURE_LOGGED = False


def _note_analytics_posture_once() -> None:
    """State the visitor cookie's posture on the boot line, in words.

    The daemon prints the same sentence; the server prints it too because
    the two processes are started separately and an operator reading only
    one of them should still be told. `DBBASIC_ANALYTICS_VISITOR_COOKIE=on`
    is the single act that makes this server store an identifier on
    somebody's device, and object_analytics.OBLIGATION says what that
    commits them to rather than merely echoing the setting back.
    """
    global _ANALYTICS_POSTURE_LOGGED
    if _ANALYTICS_POSTURE_LOGGED:
        return
    _ANALYTICS_POSTURE_LOGGED = True
    print(f"[dbbasic] Analytics: {object_analytics.visitor_cookie_posture()}",
          file=sys.stderr)


def _check_replication_settings() -> str | None:
    """At boot: a replication setting that is not valid is refused, naming
    the setting, the value given and what is allowed
    (object_replication_journal.settings, the one parser the daemon and the
    command-line tools use too). Returns the refusal. What only time can
    tell (a named collection that does not exist yet) is a warning: logged
    here at every start, and on GET /admin/ops while it holds."""
    try:
        object_replication_journal.settings()
        follower = object_replication.follower_settings()
    except object_replication_journal.ReplicationConfigError as exc:
        refusal = f"Refusing to start: {exc}"
        _LOG.error(refusal)
        print(f"[dbbasic] ERROR: {refusal}", file=sys.stderr)
        return refusal
    for warning in _replication_settings_warnings():
        _LOG.warning(warning)
        print(f"[dbbasic] replication WARNING: {warning}", file=sys.stderr)
    try:
        conflict = object_replication.role_conflict(_data_dir())
    except object_replication_journal.ReplicationError as exc:
        conflict = f"replication/state.json cannot be read or written ({exc})"
    if conflict is not None:
        # The environment and state.json disagree about what this box is
        # (object_replication.role_conflict): fail closed, as the daemon does.
        refusal = f"Refusing to start: {conflict}"
        _LOG.error(refusal)
        print(f"[dbbasic] ERROR: {refusal}", file=sys.stderr)
        return refusal
    if follower is not None:
        # The environment seeds the role once; state.json is the authority
        # after (object_replication_journal.adopt_follower_role).
        try:
            role, refusal = object_replication.adopt_role(_data_dir(), follower)
        except object_replication_journal.ReplicationError as exc:
            print(f"[dbbasic] replication: could not record the follower role ({exc})",
                  file=sys.stderr)
        else:
            if refusal is not None:
                print(f"[dbbasic] replication WARNING: not a follower yet: {refusal}",
                      file=sys.stderr)
            elif role.get("role") != object_replication_journal.ROLE_FOLLOWER:
                print(f"[dbbasic] replication WARNING: {object_replication.FOLLOWER_OF_ENV} is "
                      f"set but replication/state.json says this box is {role.get('role')}; "
                      "it keeps that role and does not pull", file=sys.stderr)
            else:
                print(f"[dbbasic] replication: follower of {follower.primary}; "
                      f"{', '.join(sorted(follower.streams))} are read-only here",
                      file=sys.stderr)
    return None


def _replication_settings_warnings() -> list[str]:
    """object_replication_journal.settings_warnings for this box; never raises."""
    try:
        return object_replication_journal.settings_warnings(_data_dir(), roots=get_object_roots())
    except Exception:  # noqa: BLE001 - a report never takes a route or a boot down
        return []


def _check_data_dir_filesystem() -> str | None:
    """At boot: file locks on a network filesystem are unreliable
    (object_data_dir_fs). Returns the refusal message when replication is
    on and the data directory is on one without
    DBBASIC_ALLOW_NETWORK_DATA_DIR=true; otherwise warns (every start, and
    on /admin/ops) and returns None. A probe that fails is not a refusal."""
    try:
        decision = object_data_dir_fs.check(
            _data_dir(), replication=object_replication_journal.enabled())
    except Exception as exc:  # noqa: BLE001 - the probe is advisory unless it finds a network fs
        print(f"[dbbasic] data directory filesystem check failed ({exc})", file=sys.stderr)
        return None
    if decision.action == object_data_dir_fs.ACTION_REFUSE:
        _LOG.error(decision.message)
        print(f"[dbbasic] ERROR: {decision.message}", file=sys.stderr)
        return decision.message
    if decision.action == object_data_dir_fs.ACTION_WARN:
        _LOG.warning(decision.message)
        print(f"[dbbasic] {decision.message}", file=sys.stderr)
    return None


def _check_replication_peers() -> str | None:
    """At boot, before the first request and before the startup settle can
    append anything: a primary with DBBASIC_REPLICATION_PEERS asks them
    whether a higher epoch exists, and is fenced if one does
    (object_replication.probe_peers). A peer that cannot be reached is the
    partition case: the box starts as primary. A bad setting refuses."""
    try:
        peers = object_replication.peer_settings()
    except object_replication_journal.ReplicationConfigError as exc:
        refusal = f"Refusing to start: {exc}"
        print(f"[dbbasic] ERROR: {refusal}", file=sys.stderr)
        return refusal
    if peers is None:
        _warn_if_unfenceable()
        return None
    try:
        result = object_replication.probe_peers(_data_dir())
    except Exception as exc:  # noqa: BLE001 - a probe that fails is the partition case
        print(f"[dbbasic] replication: the startup peer probe failed ({exc})", file=sys.stderr)
        return None
    _warn_if_unfenceable()
    if result.get("fenced"):
        print(f"[dbbasic] replication: FENCED at startup by {result['fenced_by'].get('primary')} "
              f"(epoch {result['fenced_by'].get('epoch')}); this box takes no writes",
              file=sys.stderr)
    elif result.get("probed"):
        print(f"[dbbasic] replication: peer probe: {result.get('peers')}", file=sys.stderr)
    return None


def _warn_if_unfenceable() -> None:
    """A primary with followers that nothing can fence (no peers, or a peer
    probe that cannot run): a banner, an attention item, an ops event."""
    warning = object_replication.sync_no_peers_attention(_data_dir(), log=True)
    if warning is not None:
        _LOG.warning(warning)
        print(f"[dbbasic] {'!' * 72}\n[dbbasic] replication WARNING: {warning}\n"
              f"[dbbasic] {'!' * 72}", file=sys.stderr)


def _replication_settle_at_startup() -> None:
    """With replication on, settle each replicated collection's newest
    journal batch before the first request (object_replication_journal: a
    write whose process died between its journal entry and its data is
    undone by a compensating entry, never applied), after finishing a
    restore that died part way. Every worker runs it; each collection is
    settled under its records lock. Never raises; says what it did."""
    if not object_replication_journal.enabled():
        return
    try:
        results = object_replication_journal.settle_all(_data_dir(), roots=get_object_roots())
    except Exception as exc:  # noqa: BLE001
        print(f"[dbbasic] replication: startup settle failed ({exc})", file=sys.stderr)
        return
    for collection, outcome in sorted(results.items()):
        if outcome not in ("none", "current", "off"):
            print(f"[dbbasic] replication: {collection}: journal tail {outcome}", file=sys.stderr)


def _note_reactions_posture() -> None:
    """Name, at boot, the installed handlers and schedules that cannot run here
    (flags off, croniter missing, no daemon) -- object_daemon_status.reactions_status.
    They used to do nothing in silence. Never raises; changes nothing."""
    try:
        problems = object_daemon_status.reactions_status(base_dir=_data_dir())["problems"]
    except Exception as exc:  # noqa: BLE001
        problems = [{"id": "unavailable", "impact": str(exc)[:200], "fix": "see GET /daemon/status"}]
    for problem in problems:
        print(f"[dbbasic] Reactions NOT RUNNING ({problem['id']}): {problem['impact']} "
              f"-- {problem['fix']}", file=sys.stderr)


def _note_identity_sources() -> None:
    """Say at boot when DBBASIC_IDENTITY_VERIFY_URL is set but the source is
    refused (plain http to a remote host, no shared secret for a remote host,
    no audience): it is not used, so its users cannot sign in, and the reason
    belongs in the log rather than in a stream of anonymous requests. The
    message never contains the secret. Also warn when the cache lifetime
    setting was clamped to its 60 s ceiling. Never raises."""
    try:
        error = object_identity_sources.configuration_error()
    except Exception as exc:  # noqa: BLE001
        error = f"identity source configuration could not be checked ({type(exc).__name__})"
    if error:
        message = f"Identity source refused, none is in use: {error}"
        _LOG.error(message)
        print(f"[dbbasic] ERROR: {message}", file=sys.stderr)
        return
    try:
        warning = (
            object_identity_sources.cache_ttl_warning()
            if object_identity_sources.configured_sources()
            else None
        )
    except Exception:  # noqa: BLE001
        warning = None
    if warning:
        _LOG.warning(warning)
        print(f"[dbbasic] WARNING: {warning}", file=sys.stderr)


def _note_user_code_isolation() -> None:
    """Say at boot how user objects (u_<id>_*) will run, or why they will be
    refused -- the one line an operator needs after a deploy. With the
    sandbox launcher present this also closes the data and objects
    directories to other users (object_sandbox.protect_private_dirs). Never
    raises."""
    try:
        status = object_sandbox.isolation_status()
        print(f"[dbbasic] {object_sandbox._verdict(status)}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[dbbasic] user-object isolation status unavailable: {exc}", file=sys.stderr)


def _note_wide_permission_rules() -> None:
    """Name, at boot, any allow rule that gives every signed-in user (or
    everyone) something on EVERY object and collection -- what the starter
    policy used to ship, and what no package retraction removes because it
    carries no package tag. Only says so when permission checks (enforcement
    or audit) are on, because that is when it decides anything. Never raises;
    changes nothing."""
    try:
        if not _permission_checks_enabled():
            return
        policy = object_permission_store.load_policy(_data_dir())
        wide = object_packages.wide_permission_rules(policy)
    except Exception:  # noqa: BLE001
        return
    for entry in wide:
        print(f"[dbbasic] WIDE permission rule #{entry['index']} ({entry['rule'].get('reason') or 'no reason'}): "
              f"{entry['why']} -- GET /permissions/unshipped, then PUT /permissions/policy without it "
              f"(docs/permissions-model.md)", file=sys.stderr)


def _note_policy_findings() -> None:
    """Name, at boot, each DRON mistake in the stored policy file the engine
    reads loosely (object_permission_store.stored_policy_findings): a
    misspelt key it ignores, a deny that can never apply. Same condition as
    the wide-rule note: only while permission checks are on. Never raises;
    changes nothing -- the box decides exactly as it did."""
    try:
        if not _permission_checks_enabled():
            return
        findings = (object_permission_store.stored_policy_findings(_data_dir())
                    + object_permission_store.stored_policy_warnings(_data_dir()))
    except Exception:  # noqa: BLE001
        return
    for finding in findings:
        label = ("Permission policy warning" if finding.get("kind") == "warning"
                 else "SERIOUS permission policy mistake" if finding["serious"]
                 else "Permission policy mistake")
        print(f"[dbbasic] {label}, {object_permissions.finding_text(finding)} "
              f"-- GET /permissions/status, then PUT /permissions/policy (docs/permissions-model.md)",
              file=sys.stderr)
    for warning in object_permission_store.stored_schema_warnings(_data_dir()):
        where = warning["collection"] + (f".{warning['field']}" if warning.get("field") else "")
        print(f"[dbbasic] Schema warning, {where}: {warning['today']}; {warning['fix']} "
              f"-- GET /permissions/status, then PUT /schemas/{warning['collection']}",
              file=sys.stderr)


async def _handle_lifespan(receive, send) -> None:
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            _note_build_once()
            _note_analytics_posture_once()
            _note_reactions_posture()
            _note_wide_permission_rules()
            _note_policy_findings()
            _note_user_code_isolation()
            _note_identity_sources()
            refusal = (_check_data_dir_filesystem() or _check_replication_settings()
                       or _check_replication_peers())
            if refusal is not None:
                await send({"type": "lifespan.startup.failed", "message": refusal})
                return
            _replication_settle_at_startup()
            refusal = _device_name_ownership_setting_refusal()
            if refusal is not None:
                await send({"type": "lifespan.startup.failed", "message": refusal})
                return
            try:
                _sweep_device_tokens_for_dns_names()
            except Exception:  # noqa: BLE001 - the per-request check still refuses
                pass
            refusal = _note_blocked_permission_enforcement()
            if refusal is not None:
                await send({"type": "lifespan.startup.failed", "message": refusal})
                return
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await _shutdown_worker_pool()
            await send({"type": "lifespan.shutdown.complete"})
            return


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("object_server:app", host="127.0.0.1", port=8001, reload=False)
