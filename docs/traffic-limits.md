# Traffic Limits

DBBASIC should reject bad or oversized traffic before object code runs. The
runtime keeps the object loop fast by failing early when a request is too large
or when the server is under pressure.

## Request Body Size

The ASGI server enforces a request body cap:

```text
DBBASIC_MAX_REQUEST_BYTES=1048576
```

The default is `1048576` bytes, or 1 MiB. If a request body is larger than the
configured value, the server returns:

```http
413 Payload Too Large
```

```json
{
  "status": "error",
  "error": "Request body too large",
  "max_bytes": 1048576
}
```

This applies before JSON parsing and before object execution. It checks
`Content-Length` when present and also counts streamed ASGI body chunks.

Large file upload paths should get their own file API and their own explicit
limits. Normal object `POST`, `PUT`, and `DELETE` requests should stay small.

## Concurrency

The ASGI server also enforces per-process concurrency caps:

```text
DBBASIC_MAX_CONCURRENT_REQUESTS=64
DBBASIC_MAX_CONCURRENT_EXECUTIONS=8
```

`DBBASIC_MAX_CONCURRENT_REQUESTS` limits non-health HTTP requests that are in
flight inside one server process. `/health` bypasses this limit so a monitor can
still check whether the process is alive under load.

`DBBASIC_MAX_CONCURRENT_EXECUTIONS` limits object method executions inside one
server process. Introspection routes, health checks, and other non-execution
requests do not consume object execution slots.

When either limit is full, the server returns:

```http
503 Service Unavailable
```

```json
{
  "status": "error",
  "error": "Server is busy",
  "limit": "object_executions",
  "max_concurrent": 8
}
```

A third cap protects customers from each other: a user's objects
(`u_<id>_*`) may run at most `DBBASIC_MAX_CONCURRENT_EXECUTIONS_PER_USER=3`
at once, and the next request is `429` with `Retry-After` for that user only,
so one customer's slow requests cannot fill the shared pool. The operator and
system objects are not capped per user.

Set either concurrency value to `0` to disable that app-level limit for local
experiments. Production and staging deployments should keep explicit limits.

These caps are per process. If uvicorn runs multiple workers, each worker has
its own counters. A reverse proxy or process manager still controls the total
machine-level shape.

## Rate Limits

Rate limiting is opt-in:

```text
DBBASIC_RATE_LIMIT_REQUESTS=1000
DBBASIC_RATE_LIMIT_WINDOW_SECONDS=60
```

The default `DBBASIC_RATE_LIMIT_REQUESTS=0` leaves the app-level limiter
disabled for local development. Public staging and production deployments should
set an explicit value.

When enabled, the server checks the rate limit before reading the request body
or running object code. Plain `GET /health` is excluded so external monitoring
can still tell whether the process is alive. Detailed health via
`capacity=true` or `metrics=true` is rate-limited and still requires the admin
token.

The limiter stores one timestamp bucket per identity under:

```text
data/ratelimit/
```

Those files are runtime guardrails, not application data. Backups exclude them.

Valid admin-token requests use a token bucket. Other requests use the client IP.
By default the server ignores `X-Forwarded-For` and `X-Real-IP`; enable proxy
header trust only when uvicorn is bound privately behind a trusted reverse
proxy:

```text
DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS=true
```

Each trusted proxy appends the address it saw to `X-Forwarded-For`, so the
client's address is counted from the right: by default the rightmost entry
(one proxy, such as Caddy). Entries further left were written by the client
and are ignored. With two proxies in front (a CDN, then Caddy keeping the
CDN's header), set `DBBASIC_TRUSTED_PROXY_HOPS=2`. A port is dropped
(`198.51.100.7:5678`, `[2001:db8::1]:443`); a value that is not an IP
address is ignored and the next source is used (`X-Real-IP`, then the
connection's peer). Objects see the same address as `_client_ip`.

If `X-Forwarded-For` has fewer entries than `DBBASIC_TRUSTED_PROXY_HOPS`
(more hops configured than proxies really in front), every entry present may
have been written by the client, so none is believed: the connection's peer
address is used, and `X-Real-IP` is not consulted.

With trust on, **your proxy must set `X-Forwarded-For`** (Caddy and nginx do
by default). A request that arrives without it falls through to `X-Real-IP`,
and a client can write that header itself, so a client-set `X-Real-IP` is
believed and can pick the address it is counted under. Either make the proxy
set both headers, overwriting what the client sent, or leave trust off and
bind the server where only the proxy can reach it.

When the limit is full, the server returns:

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

## Object Execution Timeout

Object execution timeout is opt-in:

```text
DBBASIC_OBJECT_TIMEOUT_SECONDS=5
```

The default `0` keeps local development on the direct in-process execution path.
When the value is above zero, object methods run in a short-lived worker process.
If the object does not finish before the wall-clock timeout, the server
terminates the worker and returns:

```http
504 Gateway Timeout
```

```json
{
  "status": "error",
  "error": "Execution failed: GET timed out for object basics_slow after 5 seconds"
}
```

Timeout failures are written to the object log with
`ObjectExecutionTimeoutError`, so Scroll and operators can see which object
timed out.

Trusted server-owned objects can opt back into the fast in-process path even
when timeouts are enabled:

```text
DBBASIC_TRUSTED_IN_PROCESS_OBJECTS=site_home,system_health
```

Use that only for reviewed objects shipped or controlled by the server operator,
such as a public homepage that receives frequent hits. Untrusted user objects
should stay on the timeout-enabled worker path.

### Warm worker pool

With a timeout set and nothing else, every HTTP-invoked object (page objects
served by site routes, `/objects/*`, webhooks) runs in a freshly spawned
interpreter. That is safe but slow. `DBBASIC_WORKER_POOL_SIZE` is off by
default (`0`); set it to keep that many long-lived worker processes warm:

```text
DBBASIC_OBJECT_TIMEOUT_SECONDS=5
DBBASIC_WORKER_POOL_SIZE=2
```

A pooled worker hands its result back as JSON. An object that returns a value
JSON cannot hold (bytes, a set, a tuple as a dict key) is answered `500` with
`Execution failed: object returned a value that is not JSON: bytes at body`
-- the type and the key path -- and the worker writes one line to the server
log with the object id and the type, never the value. The worker stays up. Without
the pool the answer is the same `500` and log line, given by the server when
it builds the JSON answer (a `bytes` body beside a `content_type` is not JSON
and is served as before, though not through the pool).

What stays the same: objects still run outside the server process, a call that
exceeds the timeout still returns the same `504` (the worker is replaced and
the pool keeps serving), errors come back in the same shape, and a source edit
to an object is picked up on the next request. The pool's workers are shut down
with the server. Objects listed in `DBBASIC_TRUSTED_IN_PROCESS_OBJECTS` still
bypass the pool and run in the server process. `DBBASIC_MAX_CONCURRENT_EXECUTIONS`
still caps how many executions are admitted; the pool size is how many of them
can actually run in parallel, so keep the pool at or below that cap.

A reasonable starting size is `2` on a small VM. Each worker used about 32 MB
of RSS after rendering one page, so budget that per worker.

Measured on one machine (Apple M1 Pro), rendering the real app-notes `/notes`
page (`site_view_render`) with 200 notes, so treat these as indicative, not as
a capacity plan:

| Mode | Page shell | Throughput |
| --- | --- | --- |
| in-process (no timeout) | about 5 ms | |
| timeout, no pool (spawn per call) | about 68 ms | about 14 req/s at 8 connections, p50 544 ms |
| timeout + pool of 4 | about 5.7 ms | about 257 req/s at 8 connections |

The benchmark is `scripts/bench/experiments/real_page_modes.sh`. The test
`tests/test_worker_pool_real_pages.py` checks that the real notes page, the
identity payload, error shape, live edits and the timeout behave the same with
and without the pool.

This boundary is intentionally narrow. It stops hung object work and releases
the execution slot, but it is not the final sandbox. CPU quotas and memory
limits are still future hardening steps.

## Capacity Health

`GET /health` stays public and cheap:

```json
{
  "status": "ok"
}
```

Detailed capacity is an operator surface and requires the admin token:

```http
GET /health?capacity=true
Authorization: Token <token>
```

It reports the configured request and object execution limits, current
in-flight slot counts, object count, storage status, version, uptime, request
counts, recent response timing, and basic process/system information. Scroll and
future station routers should use this detailed shape instead of guessing from
logs.

`GET /health?metrics=true` includes the same capacity payload plus detailed
request metrics such as status counts, top paths, and recent HTTP errors.

## High-Traffic Shape

Use layered limits:

- reverse proxy body limit before Python receives the request
- app body limit through `DBBASIC_MAX_REQUEST_BYTES`
- app request and object execution limits through the concurrency env vars
- per-IP and per-token rate limits before write or execute paths
- object execution wall-clock timeouts
- later CPU and memory isolation around worker processes

When the server is overloaded, it should return `429 Too Many Requests` for rate
limits or `503 Service Unavailable` for temporary capacity pressure. That is
better than letting a small VM run out of memory or accumulate unbounded object
work.

## Staging Defaults

For the first public staging VM:

```text
DBBASIC_MAX_REQUEST_BYTES=1048576
DBBASIC_MAX_CONCURRENT_REQUESTS=64
DBBASIC_MAX_CONCURRENT_EXECUTIONS=8
DBBASIC_OBJECT_TIMEOUT_SECONDS=5
DBBASIC_WORKER_POOL_SIZE=2
DBBASIC_RATE_LIMIT_REQUESTS=1000
DBBASIC_RATE_LIMIT_WINDOW_SECONDS=60
DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS=true
DBBASIC_ENABLE_SOURCE_WRITES=false
```

Keep source writes closed until auth, permissions, backups, and rollback checks
are working. Keep public routes narrow. Let the object server prove the loop
without allowing arbitrary public code changes.

## Cluster Direction

Local capacity should become a station signal. A single station can already
return `503` when it is full. Later, station heartbeat or health data should
include capacity fields so a cluster router can avoid saturated stations before
forwarding object work.

That signal should include request slots, execution slots, recent error rate,
and basic machine load such as CPU and memory pressure. That keeps the cluster
model simple: each station knows its own limits, and the router uses those
limits to choose where work should go.

## Logs And Garbage Collection

Traffic controls also need disk controls:

- rotate object logs before they grow forever
- gzip rotated logs at rest
- keep a bounded number of rotated logs per object
- disable noisy uvicorn access logs in systemd and rely on object logs,
  request metrics, and deliberate analytics objects
- cap journald retention for process logs
- keep backup retention explicit
- delete temp files and stale lock files only through known runtime paths

The active object log stays plain TSV so tools can tail it. Rotated logs can be
read in place with normal Unix tools such as `gzip -cd`.

## Next Limits

The request, concurrency, rate-limit, and timeout caps are only the first
boundaries. The next production-hardening steps are:

- CPU and memory isolation for untrusted object code
- a longer-lived worker pool so timeout-enabled execution does not need a new
  process per request
