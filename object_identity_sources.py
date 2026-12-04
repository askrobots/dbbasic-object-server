"""Pluggable identity sources: who is this request, according to someone else?

The server already knows four ways a request can say who it is: the admin
token, a durable API key, a local session, and (when an operator opts in)
trusted gateway headers. Each of those is resolved by object_server's
`_permission_identity`. This module is the start of a fifth kind: an
identity that another service vouches for. The first real caller is a
Django REST Framework app, whose clients send `Authorization: Token <DRF token>`
and expect this server to recognise them the way the old object server did.

The shape is deliberately small, because the plan is a shared, pluggable
identity layer later (standard protocols at the edges, our own principal
model in the middle) and the least useful thing to do now is guess at its
final form:

- An *identity source* takes the request headers and returns a `Principal`
  or None. It does not know about permissions, objects or HTTP routing.
- A source confers only the roles its allowlist names
  (DBBASIC_IDENTITY_VERIFY_ALLOWED_ROLES for http_verify). Unset means none
  at all: the upstream says who somebody is, and this box's operator says
  which of the upstream's role names mean anything here. Dropped roles are
  reported on the principal (`dropped_roles`) so the server can record them.
- Sources are *configured* (from env today), *ordered* (first hit wins) and
  *fail closed*: an exception, a timeout, a non-200, an oversized or
  malformed answer all mean "not authenticated by this source". Nothing a
  source returns can make a caller admin: `Principal` has no admin bit, and
  `resolve_principal` strips the admin role names before handing it on. The
  admin token stays the only way to be the operator.
- A principal's user id must be a positive decimal integer, because it
  becomes the `u_<id>_` object namespace. A source that answers with
  anything else has not authenticated anybody.

What was rejected:

- Letting the verify service's `is_staff`/`is_superuser` map to admin. The
  service vouches for *who* somebody is, not for what they may do on this
  box; a compromised or misconfigured upstream must not become root here.
- Caching by raw token. The cache key is a SHA-256 of the Authorization
  header value, so a memory dump or a debug print of the cache does not hand
  out credentials. Tokens are never logged.
- Following redirects and honouring HTTP(S)_PROXY. Both would send the
  caller's credential somewhere the operator did not name. The fetch here
  is plain http.client: it never follows a redirect (a 3xx is "could not
  check") and never consults proxy settings.
- A per-read timeout alone. An upstream that drips a byte every couple of
  seconds would hold one of the 8 verify slots for minutes and, eight at a
  time, shut every new token out. The timeout is a deadline for the whole
  exchange (connect, TLS, headers, body): past it the socket is shut down
  and the slot is free again.
- Plain http to anything but loopback. Every caller's credential crosses
  that wire, and so does the answer we believe: `https` is required unless
  the host is 127.0.0.0/8, ::1 or `localhost` (checked when the source is
  configured and again before every call).
- Trusting whoever answers. The two sides authenticate each other: this
  server sends a shared secret (`X-DBBASIC-Verify-Secret`, from
  DBBASIC_IDENTITY_VERIFY_SECRET; required for a non-loopback URL) so the
  upstream knows the caller is a box it serves, and the upstream must name
  this box in its answer (`"audience"`, equal to DBBASIC_IDENTITY_AUDIENCE)
  so an answer minted for another service is not replayed here. A missing
  or different audience authenticates nobody.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Protocol

IDENTITY_VERIFY_URL_ENV = "DBBASIC_IDENTITY_VERIFY_URL"
# The server-to-server secret sent with each verify request. Never logged,
# never in an error message, never in a repr.
IDENTITY_VERIFY_SECRET_ENV = "DBBASIC_IDENTITY_VERIFY_SECRET"
# This server's name as the upstream must write it in "audience".
IDENTITY_AUDIENCE_ENV = "DBBASIC_IDENTITY_AUDIENCE"
# Comma-separated roles the verify source may confer. Unset or empty: none.
IDENTITY_ALLOWED_ROLES_ENV = "DBBASIC_IDENTITY_VERIFY_ALLOWED_ROLES"
VERIFY_SECRET_HEADER = "X-DBBASIC-Verify-Secret"
AUDIENCE_HEADER = "X-DBBASIC-Audience"
MIN_SECRET_LENGTH = 16

HTTP_VERIFY_TIMEOUT_SECONDS = 3.0
HTTP_VERIFY_MAX_RESPONSE_BYTES = 64 * 1024
POSITIVE_CACHE_ENV = "DBBASIC_IDENTITY_CACHE_TTL_SECONDS"
# How long a "yes, that token is user N" answer is trusted. Short on purpose:
# it is also how long a revoked token keeps working unless the upstream calls
# POST /admin/identity/sources/forget.
POSITIVE_CACHE_SECONDS = 30.0
# The ceiling on any cached answer, whatever the setting says (a larger one
# is clamped, with a startup warning) and whatever the upstream's answer
# says (nothing in it is read as a lifetime).
MAX_CACHE_SECONDS = 60.0
NEGATIVE_CACHE_SECONDS = 10.0
# The cache is bounded: a stream of random tokens can only ever occupy this
# many entries (expired ones go first, then the oldest).
CACHE_MAX_ENTRIES = 4096
# In-flight verify calls across the process. Past this a request is simply
# not authenticated by this source (fail closed) rather than queueing a
# thread per stranger with a made-up token.
MAX_CONCURRENT_VERIFICATIONS = 8

# Role names a source may never confer. The server additionally strips the
# active permission policy's admin_roles (see object_server).
NEVER_GRANTED_ROLES = frozenset({"admin", "superuser"})

_NUMERIC_USER_ID_RE = re.compile(r"^[0-9]{1,18}$")
_CANONICAL_USER_ID_RE = re.compile(r"^[1-9][0-9]{0,17}$")
# The same shape object_identity accepts for account ids.
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_ROLE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# Visible ASCII, no spaces: it goes in an HTTP header verbatim.
_SECRET_RE = re.compile(r"^[\x21-\x7e]{%d,512}$" % MIN_SECRET_LENGTH)
_AUDIENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,255}$")
_MAX_ROLES = 32


@dataclass(frozen=True)
class Principal:
    """Who a source says the caller is. Never carries admin."""

    user_id: str
    source: str
    account_id: str | None = None
    roles: tuple[str, ...] = ()
    display_name: str | None = None
    # Roles the upstream named that were not conferred (not allowlisted, or
    # an admin name). Informational: for the server's ops log.
    dropped_roles: tuple[str, ...] = ()


class IdentityUnavailable(Exception):
    """The source could not be asked (busy, down, timed out, 5xx).

    Different from "not authenticated": the caller carried a credential we
    were unable to check, so the honest answer is 503, not anonymous.
    """


class IdentitySource(Protocol):
    """Anything with a `name` and a `resolve(headers) -> Principal | None`.

    `headers` are lower-cased request headers. `resolve` may raise; the
    caller treats that as "not authenticated" (fail closed).
    """

    name: str

    def resolve(self, headers: Mapping[str, str]) -> Principal | None: ...


def normalize_user_id(value: Any) -> str | None:
    """A positive decimal user id as a canonical string, else None.

    `True` is an int in Python and JSON; it is not a user id. Leading zeros
    are normalised away so `007` and `7` name one namespace, `u_7_`.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not _NUMERIC_USER_ID_RE.fullmatch(text):
        return None
    number = int(text)
    if number <= 0:
        return None
    return str(number)


def _clean_roles(value: Any, *, forbidden: Iterable[str] = ()) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    blocked = {role.lower() for role in NEVER_GRANTED_ROLES} | {
        str(role).lower() for role in forbidden
    }
    roles: list[str] = []
    for item in value[:_MAX_ROLES]:
        if not isinstance(item, str) or not _ROLE_RE.fullmatch(item):
            continue
        if item.lower() in blocked:
            continue
        if item not in roles:
            roles.append(item)
    return tuple(roles)


def _shaped_roles(value: Any) -> tuple[str, ...]:
    """Every well-formed role name in an upstream list (deduplicated, capped)."""
    if not isinstance(value, (list, tuple)):
        return ()
    roles: list[str] = []
    for item in value[:_MAX_ROLES]:
        if isinstance(item, str) and _ROLE_RE.fullmatch(item) and item not in roles:
            roles.append(item)
    return tuple(roles)


def parse_allowed_roles(raw: str | None) -> frozenset[str]:
    """The roles a source may confer, from a comma-separated setting.

    Empty or unset is the empty set (no roles). A malformed name raises
    ValueError, refusing the source rather than guessing what was meant.
    """
    roles: set[str] = set()
    for item in (raw or "").split(","):
        name = item.strip()
        if not name:
            continue
        if not _ROLE_RE.fullmatch(name):
            raise ValueError(
                f"{IDENTITY_ALLOWED_ROLES_ENV} has a malformed role name "
                "(letters, digits and _ . : - only, at most 64 characters)"
            )
        roles.add(name)
    return frozenset(roles)


def _optional_text(value: Any, limit: int = 200) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, str)):
        text = str(value).strip()
        return text[:limit] or None
    return None


AUDIENCE_MISSING = "audience_missing"
AUDIENCE_MISMATCH = "audience_mismatch"
# A 200 whose body is not a JSON object at all: an HTML page (an upstream
# that redirects to its login page), a list, something that does not parse.
NOT_JSON = "not_json"
# A 403 from the upstream: it refuses this server's request itself (a wrong
# or missing X-DBBASIC-Verify-Secret, or an X-DBBASIC-Audience it does not
# serve), whatever the token. A 401 is one token it does not know and is
# not recorded.
UPSTREAM_FORBIDDEN = "upstream_forbidden"
# The upstream could not be reached, timed out, or answered something that is
# not an answer (5xx, 429, a redirect, 404). Callers get 503. The newest
# problem wins: this one replaces the refusals above, and any of them replaces
# this one (see _note_audience).
UPSTREAM_UNAVAILABLE = "upstream_unavailable"


def audience_problem(payload: Any, audience: str) -> str | None:
    """Why a 200 verify answer is not addressed to this server, or None.

    NOT_JSON: not a JSON object. AUDIENCE_MISSING: a JSON object with no "audience" key (an upstream that
    has not been updated to echo it). AUDIENCE_MISMATCH: the key is there but
    is not this server's name. This only names the reason for an operator;
    principal_from_verify_payload does the refusing.
    """
    if not isinstance(payload, Mapping):
        return NOT_JSON
    if "audience" not in payload:
        return AUDIENCE_MISSING
    claimed = payload.get("audience")
    if not audience or not isinstance(claimed, str) or claimed != audience:
        return AUDIENCE_MISMATCH
    return None


def principal_from_verify_payload(
    payload: Any, *, source: str, audience: str
) -> Principal | None:
    """Map a DRF-style /api/auth/verify/ answer to a principal.

    Shape: `{"audience": "<this box>", "user_id": <int|str>, "username":
    "..."}`, optionally `account_id` and `roles`. `audience` must be a string
    equal to this server's configured audience; anything else (missing, a
    list, another name) is an answer meant for someone else.
    `is_staff`/`is_superuser` are read by nobody: see the module docstring.
    """
    if not isinstance(payload, Mapping):
        return None
    claimed = payload.get("audience")
    if not audience or not isinstance(claimed, str) or claimed != audience:
        return None
    raw_id = payload.get("user_id")
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        raw_id = str(raw_id)
    # Strict: a canonical positive integer. "007", " 7" and "7 " are not
    # the same credential-to-namespace mapping the upstream means.
    if not isinstance(raw_id, str) or not _CANONICAL_USER_ID_RE.fullmatch(raw_id):
        return None
    user_id = raw_id
    account_id = None
    if payload.get("account_id") is not None:
        raw_account = payload.get("account_id")
        if not isinstance(raw_account, str) or not _ACCOUNT_ID_RE.fullmatch(raw_account):
            return None
        account_id = raw_account
    named = _shaped_roles(payload.get("roles"))
    roles = _clean_roles(list(named))
    return Principal(
        user_id=user_id,
        source=source,
        account_id=account_id,
        roles=roles,
        display_name=_optional_text(payload.get("username") or payload.get("display_name")),
        dropped_roles=tuple(role for role in named if role not in roles),
    )


def is_loopback_host(host: str | None) -> bool:
    """True for `localhost`, 127.0.0.0/8 and ::1 -- nothing that needs DNS
    beyond the name `localhost` itself, and no spelling tricks (`0x7f.1`,
    `127.0.0.1.example.com` are not loopback)."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_transport(url: str) -> bool:
    """Raise ValueError unless `url` may carry a credential: https, or http to
    a loopback host. Returns whether the host is loopback."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"{IDENTITY_VERIFY_URL_ENV} must be an https:// URL "
            "(http:// only for a loopback host)"
        )
    try:
        host = parsed.hostname
        parsed.port  # noqa: B018 -- raises ValueError on a bad port
    except ValueError:
        raise ValueError(f"{IDENTITY_VERIFY_URL_ENV} has an invalid host or port") from None
    if not host:
        raise ValueError(f"{IDENTITY_VERIFY_URL_ENV} must name a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{IDENTITY_VERIFY_URL_ENV} must not carry user:password@")
    loopback = is_loopback_host(host)
    if parsed.scheme != "https" and not loopback:
        raise ValueError(
            f"{IDENTITY_VERIFY_URL_ENV} must use https:// unless its host is loopback "
            "(127.0.0.0/8, ::1, localhost)"
        )
    return loopback


def _default_fetch(
    url: str,
    authorization: str,
    timeout: float,
    max_bytes: int,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, bytes, str]:
    """GET `url` forwarding the caller's Authorization header verbatim, plus
    `extra_headers` (the shared secret and audience).

    Returns (status, body, content_type); the body is read only for a 200.
    Raises on transport errors, a URL that is not https/loopback, an
    oversized body, and the deadline: `timeout` bounds the whole exchange,
    not each socket read. No redirect is followed and no proxy is used.
    """
    check_transport(url)
    parsed = urllib.parse.urlsplit(url)
    headers = dict(extra_headers or {})
    headers.update({"Authorization": authorization, "Accept": "application/json"})
    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout,
            context=ssl.create_default_context(),
        )
    else:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    expired = threading.Event()

    def _expire() -> None:
        expired.set()
        sock = connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    watchdog = threading.Timer(timeout, _expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return response.status, b"", ""
        body = response.read(max_bytes + 1)
        if expired.is_set():
            raise TimeoutError("identity verify deadline passed")
        if len(body) > max_bytes:
            raise ValueError("identity verify response too large")
        return response.status, body, response.getheader("Content-Type", "") or ""
    finally:
        watchdog.cancel()
        connection.close()


Fetch = Callable[..., "tuple[int, bytes, str]"]


def _is_json_content_type(value: str) -> bool:
    media = value.split(";", 1)[0].strip().lower()
    return media == "application/json"


@dataclass
class HttpVerifySource:
    """Forward `Authorization: Token|Bearer ...` to a trusted verify URL.

    HTTP 200 with a JSON object naming a numeric `user_id` is a principal;
    anything else is not. Positive answers are cached for 30 s by default
    (DBBASIC_IDENTITY_CACHE_TTL_SECONDS), definite refusals for 10 s, keyed
    by a hash of the header value. Transport failures are never cached.

    The URL must point at a service the operator trusts and controls (an
    internal address of the app that issued the tokens): every caller's
    credential is sent to it. It must be https unless the host is loopback,
    a non-loopback source needs `secret`, and every source needs `audience`.
    """

    url: str
    audience: str = ""
    secret: str = field(default="", repr=False)
    name: str = "http_verify"
    # The roles this source may confer; the default confers none.
    allowed_roles: frozenset[str] = frozenset()
    timeout: float = HTTP_VERIFY_TIMEOUT_SECONDS
    max_bytes: int = HTTP_VERIFY_MAX_RESPONSE_BYTES
    positive_ttl: float = POSITIVE_CACHE_SECONDS
    negative_ttl: float = NEGATIVE_CACHE_SECONDS
    max_entries: int = CACHE_MAX_ENTRIES
    fetch: Fetch = _default_fetch
    clock: Callable[[], float] = time.monotonic
    _cache: dict[str, tuple[float, Principal | None]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _generation: int = field(default=0, repr=False)
    _inflight: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(MAX_CONCURRENT_VERIFICATIONS),
        repr=False,
    )
    # reason -> (how many answers were refused for it, clock time of the
    # last): a 403, or a 200 not addressed to this server. Emptied by a 200
    # that names this server. Reasons only:
    # nothing from the token or the answer is kept.
    _audience_refusals: dict[str, tuple[int, float]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.positive_ttl = _clamped_ttl(self.positive_ttl, POSITIVE_CACHE_SECONDS)
        self.negative_ttl = _clamped_ttl(self.negative_ttl, NEGATIVE_CACHE_SECONDS)
        loopback = check_transport(self.url)
        if self.secret and not _SECRET_RE.fullmatch(self.secret):
            raise ValueError(
                f"{IDENTITY_VERIFY_SECRET_ENV} must be {MIN_SECRET_LENGTH} to 512 visible "
                "ASCII characters with no spaces"
            )
        if not self.secret and not loopback:
            raise ValueError(
                f"{IDENTITY_VERIFY_SECRET_ENV} must be set for a {IDENTITY_VERIFY_URL_ENV} "
                "whose host is not loopback"
            )
        if not _AUDIENCE_RE.fullmatch(self.audience or ""):
            raise ValueError(
                f"{IDENTITY_AUDIENCE_ENV} must be set (this server's name as the verify "
                "service writes it in \"audience\": letters, digits and _ . : @ / -)"
            )

    def _outbound_headers(self) -> dict[str, str]:
        headers = {AUDIENCE_HEADER: self.audience}
        if self.secret:
            headers[VERIFY_SECRET_HEADER] = self.secret
        return headers

    @staticmethod
    def cache_key(authorization: str) -> str:
        return hashlib.sha256(authorization.encode("utf-8", "surrogatepass")).hexdigest()

    def _credential(self, headers: Mapping[str, str]) -> str | None:
        authorization = (headers.get("authorization") or "").strip()
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() not in {"token", "bearer"} or not token.strip():
            return None
        if len(authorization) > 4096 or any(c in authorization for c in "\r\n"):
            return None
        return authorization

    def cached(self, headers: Mapping[str, str]) -> tuple[bool, Principal | None]:
        """(hit, principal) from the cache only; never calls out."""
        authorization = self._credential(headers)
        if authorization is None:
            return True, None
        key = self.cache_key(authorization)
        now = self.clock()
        with self._lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] > now:
                return True, entry[1]
        return False, None

    def resolve(self, headers: Mapping[str, str]) -> Principal | None:
        authorization = self._credential(headers)
        if authorization is None:
            return None
        hit, principal = self.cached(headers)
        if hit:
            return principal

        if not self._inflight.acquire(blocking=False):
            # Saturated: we cannot check this credential. Not cached.
            raise IdentityUnavailable("identity verification is busy")
        with self._lock:
            generation = self._generation
        try:
            principal, definite = self._verify(authorization)
        finally:
            self._inflight.release()
        if not definite:
            raise IdentityUnavailable("identity verification is unavailable")
        self._store(self.cache_key(authorization), principal, generation)
        return principal

    def _verify(self, authorization: str) -> tuple[Principal | None, bool]:
        """(principal, definite). Not definite = transport trouble: do not cache."""
        try:
            # Again at call time: a source is a plain object and its url can
            # be changed after construction.
            check_transport(self.url)
            if not self.secret and not is_loopback_host(urllib.parse.urlsplit(self.url).hostname):
                return None, False
            result = self.fetch(
                self.url, authorization, self.timeout, self.max_bytes, self._outbound_headers()
            )
            status, body = result[0], result[1]
            content_type = result[2] if len(result) > 2 else ""
        except Exception:  # noqa: BLE001 -- any failure is "could not check"
            self._note_audience(UPSTREAM_UNAVAILABLE)
            return None, False
        if status == 403:
            self._note_audience(UPSTREAM_FORBIDDEN)
            return None, True
        if status == 401:
            return None, True
        if status != 200:
            self._note_audience(UPSTREAM_UNAVAILABLE)
            return None, False  # 5xx, 429, redirects, 404: not an answer
        if not _is_json_content_type(content_type):
            self._note_audience(NOT_JSON)
            return None, True
        if len(body) > self.max_bytes:
            return None, True
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._note_audience(NOT_JSON)
            return None, True
        self._note_audience(audience_problem(payload, self.audience))
        return (
            principal_from_verify_payload(payload, source=self.name, audience=self.audience),
            True,
        )

    def _note_audience(self, problem: str | None) -> None:
        """Remember that the upstream refused this server (403) or answered
        200 with something that is not a JSON object or lacks this server's
        audience (or forget it all, once a 200 names this server). Changes
        no answer."""
        now = self.clock()
        with self._lock:
            if problem is None:
                self._audience_refusals.clear()
            elif problem == UPSTREAM_UNAVAILABLE:
                # Newest wins: an outage replaces an older refusal, so a stale
                # "refusing (403)" alert cannot hide it.
                count = self._audience_refusals.get(problem, (0, 0.0))[0]
                self._audience_refusals.clear()
                self._audience_refusals[problem] = (count + 1, now)
            else:
                self._audience_refusals.pop(UPSTREAM_UNAVAILABLE, None)
                count = self._audience_refusals.get(problem, (0, 0.0))[0]
                self._audience_refusals[problem] = (count + 1, now)

    def audience_refusals(self) -> dict[str, tuple[int, float]]:
        """reason -> (answers refused so far, seconds since the last one),
        for UPSTREAM_UNAVAILABLE / UPSTREAM_FORBIDDEN / NOT_JSON / AUDIENCE_MISSING / AUDIENCE_MISMATCH.
        Empty once the upstream has answered 200 with this server's audience."""
        now = self.clock()
        with self._lock:
            return {
                reason: (count, max(0.0, now - at))
                for reason, (count, at) in self._audience_refusals.items()
            }

    def _store(self, key: str, principal: Principal | None, generation: int | None = None) -> None:
        now = self.clock()
        ttl = self.positive_ttl if principal is not None else self.negative_ttl
        # Again here: the fields are plain attributes and can be changed later.
        ttl = _clamped_ttl(ttl, 0.0)
        with self._lock:
            if generation is not None and generation != self._generation:
                return  # a forget happened while this lookup was in flight
            if key not in self._cache and len(self._cache) >= self.max_entries:
                for stale in [k for k, (expires, _) in self._cache.items() if expires <= now]:
                    del self._cache[stale]
                while len(self._cache) >= self.max_entries:
                    del self._cache[next(iter(self._cache))]
            self._cache.pop(key, None)
            self._cache[key] = (now + ttl, principal)

    def forget(self, token_hash: str | None = None) -> int:
        """Drop one cached answer (by SHA-256 of the Authorization value) or all.

        Returns how many entries were dropped. Lookups already in flight will
        not store their answer.
        """
        with self._lock:
            self._generation += 1
            if token_hash is None:
                count = len(self._cache)
                self._cache.clear()
                return count
            return 1 if self._cache.pop(token_hash, None) is not None else 0

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()


# --- configuration --------------------------------------------------------

_CONFIGURED: tuple[tuple[str, ...], tuple[IdentitySource, ...]] | None = None
_CONFIGURED_LOCK = threading.Lock()


def _config_signature() -> tuple[str, ...]:
    # The secret is held as a digest here, so changing it rebuilds the source
    # without a second plain copy living in the signature.
    secret = os.environ.get(IDENTITY_VERIFY_SECRET_ENV, "").strip()
    return (
        os.environ.get(IDENTITY_VERIFY_URL_ENV, "").strip(),
        os.environ.get(POSITIVE_CACHE_ENV, "").strip(),
        hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest() if secret else "",
        os.environ.get(IDENTITY_AUDIENCE_ENV, "").strip(),
        os.environ.get(IDENTITY_ALLOWED_ROLES_ENV, "").strip(),
    )


def _source_from_env(verify_url: str) -> HttpVerifySource:
    """Raises ValueError (never naming the secret) for a refused configuration."""
    return HttpVerifySource(
        url=verify_url,
        audience=os.environ.get(IDENTITY_AUDIENCE_ENV, "").strip(),
        secret=os.environ.get(IDENTITY_VERIFY_SECRET_ENV, "").strip(),
        positive_ttl=positive_cache_seconds(),
        allowed_roles=parse_allowed_roles(os.environ.get(IDENTITY_ALLOWED_ROLES_ENV)),
    )


def _clamped_ttl(value: Any, fallback: float) -> float:
    """A cache lifetime in [0, MAX_CACHE_SECONDS]; `fallback` for nonsense."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return fallback
    return float(min(max(value, 0.0), MAX_CACHE_SECONDS))


def _configured_cache_seconds() -> float | None:
    """The setting as a number, or None when unset or not a usable number."""
    raw = os.environ.get(POSITIVE_CACHE_ENV, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if value != value or value < 0:
        return None
    return value


def positive_cache_seconds() -> float:
    """DBBASIC_IDENTITY_CACHE_TTL_SECONDS, default 30, clamped to 60."""
    value = _configured_cache_seconds()
    if value is None:
        return POSITIVE_CACHE_SECONDS
    return min(value, MAX_CACHE_SECONDS)


def cache_ttl_warning() -> str | None:
    """A sentence for startup when the configured lifetime was clamped."""
    value = _configured_cache_seconds()
    if value is None or value <= MAX_CACHE_SECONDS:
        return None
    return (
        f"{POSITIVE_CACHE_ENV}={os.environ.get(POSITIVE_CACHE_ENV, '').strip()} is above the "
        f"{int(MAX_CACHE_SECONDS)} s ceiling; verified identities are cached for "
        f"{int(MAX_CACHE_SECONDS)} s."
    )


def forget(token_hash: str | None = None) -> int:
    """Drop cached verify answers on every configured source."""
    return sum(
        source.forget(token_hash)
        for source in configured_sources()
        if hasattr(source, "forget")
    )


def configured_sources() -> tuple[IdentitySource, ...]:
    """The sources the environment turns on, in order. Empty when none.

    Rebuilt when the env changes (tests flip it); otherwise the same
    instances are returned so their caches survive between requests. A
    misconfigured source (a URL that is not https or loopback, a missing
    secret for a remote host, no audience) yields no source at all -- nobody
    is authenticated by a source the operator did not configure correctly.
    configuration_error() says why.
    """
    global _CONFIGURED
    signature = _config_signature()
    with _CONFIGURED_LOCK:
        if _CONFIGURED is not None and _CONFIGURED[0] == signature:
            return _CONFIGURED[1]
        sources: list[IdentitySource] = []
        verify_url = signature[0]
        if verify_url:
            try:
                sources.append(_source_from_env(verify_url))
            except ValueError:
                pass
        _CONFIGURED = (signature, tuple(sources))
        return _CONFIGURED[1]


def configuration_error() -> str | None:
    """A sentence for status pages when the env names a source we refused."""
    verify_url = os.environ.get(IDENTITY_VERIFY_URL_ENV, "").strip()
    if not verify_url:
        return None
    try:
        _source_from_env(verify_url)
    except ValueError as exc:
        return str(exc)
    return None


def resolve_principal(
    headers: Mapping[str, str],
    sources: Iterable[IdentitySource] | None = None,
    *,
    forbidden_roles: Iterable[str] = (),
    raise_unavailable: bool = False,
) -> Principal | None:
    """First principal any source vouches for, admin roles stripped.

    Only roles in the source's `allowed_roles` survive; a source without
    that attribute confers none. Every role named but not conferred is in
    the result's `dropped_roles`.

    A source that raises is skipped: it authenticated nobody. A source that
    says IdentityUnavailable is skipped too, but with `raise_unavailable`
    the error is re-raised when no other source vouched for the caller.
    """
    unavailable: IdentityUnavailable | None = None
    for source in configured_sources() if sources is None else sources:
        try:
            principal = source.resolve(headers)
        except IdentityUnavailable as exc:
            unavailable = exc
            continue
        except Exception:  # noqa: BLE001 -- fail closed per source
            continue
        if principal is None:
            continue
        user_id = normalize_user_id(principal.user_id)
        if user_id is None:
            continue
        allowed = getattr(source, "allowed_roles", None)
        if not isinstance(allowed, (set, frozenset)):
            allowed = frozenset()
        named = _shaped_roles(list(principal.roles) + list(principal.dropped_roles))
        roles = tuple(
            role
            for role in _clean_roles(list(principal.roles), forbidden=forbidden_roles)
            if role in allowed
        )
        return Principal(
            user_id=user_id,
            source=principal.source,
            account_id=principal.account_id,
            roles=roles,
            display_name=principal.display_name,
            dropped_roles=tuple(role for role in named if role not in roles),
        )
    if unavailable is not None and raise_unavailable:
        raise unavailable
    return None
