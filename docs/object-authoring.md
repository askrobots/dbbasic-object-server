# Object Authoring

This document describes the object shape supported by the current public server
slice. It is intentionally small and should stay compatible with the working
private runtime while the hardened runtime moves into this repository.

## Source Location

Object source lives under `objects/` by default:

```text
objects/site/home.py
objects/basics/counter.py
objects/users/42/deals.py
```

The source root can be changed for deployments:

```text
DBBASIC_OBJECTS_DIR=/var/lib/dbbasic-object-server/objects
```

Object IDs are derived from paths:

- `objects/site/home.py` becomes `site_home`
- `objects/basics/counter.py` becomes `basics_counter`
- `objects/users/42/deals.py` becomes `u_42_deals`

## Methods

An object is a Python file that can define HTTP-style methods:

```python
def GET(request):
    return {"status": "ok"}

def POST(request):
    return {"status": "created", "payload": request}
```

`GET` receives query parameters. `POST`, `PUT`, and `DELETE` receive the parsed
request body plus query parameters where the HTTP contract allows it.

## Request Identity

Every request payload includes a server-controlled `_identity` key describing
the resolved caller, so objects can render per-user pages and make per-user
decisions without hand-rolling auth:

```python
def GET(request):
    identity = request["_identity"]
    if identity["user_id"] is None:
        return {"status": 401, "error": "Sign in first"}
    return {"hello": identity["user_id"], "roles": identity["roles"]}
```

`_identity` contains `user_id`, `account_id`, `roles`, `subscriptions`, and
`auth_method` (`admin_token`, `session_token`, `session_cookie`,
`trusted_headers`, or `anonymous`). The server overwrites any client-supplied
`_identity` value before the object runs, so it cannot be spoofed through the
request body or query string. Anonymous requests still receive the key with
`user_id` set to `None`.

A user object that its owner shares with other users uses the same key to
decide what each of them sees, for example to leave phone numbers out of a
list for everyone but the owner: see
[user-object-sharing.md](user-object-sharing.md).

`_client_ip` is the address the request came from, as a string (IPv6 in its
short form), or `None` when the object runs outside an HTTP request (a
trigger, a schedule, a queue message). Like `_identity` it is always set by
the server, so a caller cannot supply its own, and an object calling another
passes on the address of the request that started the chain, never one it
chooses. A user object answering anyone but its owner (a user it is shared
with, a site visitor, the operator) gets `None`: one customer's code is not
told another person's address. Behind a reverse proxy it is the proxy's view
of the client only when the operator trusts proxy headers (see
[traffic-limits.md](traffic-limits.md)); otherwise it is the proxy's own
address.

This is by design: the owner of a shared object must not be able to learn
the addresses of the people it is shared with. It has a consequence for
limits keyed on the address. In a shared object every grantee arrives with
`_client_ip` `None`, so a per-IP limit (one vote per address, a per-address
rate limit) puts all of them in one bucket: the first grantee uses it up and
the rest are refused. In a shared object, key such limits on
`_identity["user_id"]` instead; the address is only useful for the owner's
own requests and for objects reached by anonymous visitors on a site route.

A caller that presents a device token (`ddt_...`, see
[device-tokens.md](device-tokens.md)) arrives as anonymous (`user_id`
`None`, no roles) with `auth_method` `device_token`, and `_identity` gains
one more key, `device`: `{"name": "den.example.net"}`, the normalised DNS
name the token was issued for. Only the server sets it, the same way it sets
the rest of `_identity`, so an object that updates a DNS record can trust
it: check that the name the request asks to change equals
`request["_identity"]["device"]["name"]`. A bad device token never reaches an
object; the server answers 401 first.

## Runtime Helpers

Loaded object modules receive a small set of runtime helpers. The current public
runtime injects:

```python
_state_manager.get(key, default=None)
_state_manager.set(key, value)
_state_manager.increment(key, delta=1)  # -> new value; missing key starts at 0
_state_manager.get_all()
_state_manager.reload()

_logger.debug(message, **fields)
_logger.info(message, **fields)
_logger.warning(message, **fields)
_logger.error(message, **fields)
```

State is stored under `<DBBASIC_DATA_DIR>/state/{object_id}/state.tsv` (`DBBASIC_DATA_DIR` defaults
to `data`, so `data/state/{object_id}/state.tsv`; the Docker image sets it to
`/data/state`, which makes the path `/data/state/state/{object_id}/state.tsv`:
the second `state` is the subdirectory, not a mistake). Writers
(`set`, `delete`, `increment`, ...) hold a per-file lock (thread lock plus an
`flock` on `state.tsv.lock`), so `increment` is exact across threads, warm
pool workers and spawned processes. A non-numeric existing value raises
`TypeError` and is left unchanged. Logs are stored under
`<DBBASIC_DATA_DIR>/logs/{object_id}/log.tsv`. The active log is plain TSV. Rotated logs are
gzip-compressed by default and can still be read by the server.

User-namespace objects (`u_<uid>_*`) get these same helpers as proxies
across a sandbox boundary, with a few deliberate differences (`files_dir`,
`update(after_set=...)`, and loaded *system* objects expose only `execute`);
see [runtime-contract.md "User Object Isolation"](runtime-contract.md#user-object-isolation).

### `_files`: per-object file storage

```python
_files.put(filename, content: bytes) -> None      # create or replace
_files.get(filename) -> bytes                     # FileNotFoundError if missing
_files.delete(filename) -> None                   # a missing file is not an error
_files.list() -> [{"name": str, "size": int, "modified": float}, ...]
_files.exists(filename) -> bool
_files.files_dir                                  # pathlib.Path of the directory (system objects only)
```

`files_dir` is not available to user objects (`u_<id>_*`): reading it raises
`PermissionError`, because the sandbox cannot open that directory. Use
`put`/`get`/`delete`/`list`/`exists`. Files live in `<DBBASIC_DATA_DIR>/files/<object_id>/`
(`/data/state/files/<object_id>/` in the Docker image; the sandbox cannot see it) and are the same files
the HTTP object-file API serves (`object_files.py` does all path handling).
Each object's `_files` is bound to its own object id and cannot name another's.
Names may contain `/` subdirectories; `..`, absolute paths, NUL, empty names
and symlinks that leave the directory raise `ValueError`. `put` accepts bytes
only (`TypeError` otherwise) and refuses content larger than
`DBBASIC_MAX_OBJECT_FILE_BYTES` (default 1 MiB, the same limit as the HTTP
file API) with `ValueError`. `list()` includes files in subdirectories (names
are relative, `a/b.txt`); the old server listed only the top level.

### `_runtime`: calling another object

```python
other = _runtime.load_object("tools_ocr")        # an object id, not a path
result = other.execute("POST", {"image": "..."}) # whatever the method returns
other.state_manager, other.file_manager, other.logger, other.object_id
```

Ids resolve exactly as for HTTP requests (`object_namespace.resolve_object_id`).
Paths such as `examples/x.py` are not accepted. Errors, all subclasses of
`object_runtime_helpers.CompositionError`: `CompositionNotFoundError`
(`LookupError`), `CompositionDeniedError` (`PermissionError`) and
`CompositionDepthError`.

Namespace rule (fail closed): an object in a user namespace (`u_<uid>_...`)
may load only objects in its own namespace (`u_<same uid>_...`) and non-user
(system or package) objects. It can never load `u_<other>_*`; the refusal is
the same whether or not the target exists. Non-user objects may load any
object. The loaded object runs inside the caller's process with the caller's
isolation (pool worker, spawned child, or in-process) and its own `_files` and
`_state_manager`. A locked check may not load objects at all.

Call depth is limited to `object_runtime_helpers.MAX_COMPOSITION_DEPTH` (8)
nested executions per call chain, counting the outermost request; an object
that calls itself, or A -> B -> A, fails with `CompositionDepthError`. This is
not a sandbox: an object can still import modules and touch the filesystem.

### `_schedule` / `_unschedule`: running a method on a timer

```python
_schedule(1800, "refresh")   # run refresh() every 30 minutes; returns the task row
_unschedule("refresh")       # stop that one; returns how many tasks went
_unschedule()                # stop every method this object scheduled
```

The askrobots signatures, so ported objects (weather and RSS caches, the scan
processor, `basics/ticker.py`) run unchanged, including their
`if _scheduler_registered or not _schedule:` guards. Each call writes one
`interval` task on the daemon's scheduler board (`object_schedule.py`), keyed
by (object id, method): calling again is an update, and calling again with the
same interval changes nothing -- so calling it on every request is safe. The
daemon (`object_daemon.py`, which must be running: see the deployment docs)
calls the method by its exact name with **no arguments** (or the empty payload
if its signature requires one), through the normal execution path. It runs as
itself: no caller's identity is attached.

Rules: the method must be a public function the object defines (a name not
starting with `_`; checked when you schedule); intervals are whole seconds, at
least `DBBASIC_SCHEDULE_MIN_INTERVAL_SECONDS` (default 5). User objects
(`u_<uid>_*`) may schedule only themselves, at least every
`DBBASIC_SCHEDULE_USER_MIN_INTERVAL_SECONDS` (default 60), and one user's
objects hold at most `DBBASIC_SCHEDULE_USER_MAX_TASKS` (default 10)
schedules. Refusals raise `ValueError`. If the object or the method later
disappears, the daemon skips the task and logs it once; destroying the object
(`DELETE ?destroy=true`) removes its tasks. Unlike the old server, schedules
survive restarts, appear in `GET /daemon/scheduler/tasks`, and an interval
counts from the last run, so a stopped daemon does not owe a backlog.

## Default Storage And Integrations

The default DBBASIC object should not need a separate database. Source, state,
logs, files, and versions are file-backed so a useful app can start on one VM
with normal Unix paths and backups.

Objects can still connect to SQL databases, SQLite files, HTTP APIs, AI APIs, or
other services when a workload needs them. Those integrations should be explicit
object behavior or package behavior, not hidden platform requirements.

This keeps the base stack small while leaving room for:

- SQL/reporting objects
- schema and relationship inspectors
- API connector objects
- migration objects
- AI-assisted query and data tools

DBBASIC Scroll can expose SQL, schema, and diagram screens, but those should be
capabilities of the object system rather than proof that every app needs a
database tier by default.

Schema still matters. The difference is that DBBASIC should let schemas,
validation rules, relationships, and generated admin screens live close to the
objects and packages that use them. That avoids forcing every small app through
an external database, migration, ORM, admin, and deployment loop before the app
has proved it needs that weight.

```mermaid
flowchart LR
    subgraph DB["Database-first loop"]
        D1["Design schema"] --> D2["Run migration"]
        D2 --> D3["Update model/ORM"]
        D3 --> D4["Update route/view/controller"]
        D4 --> D5["Deploy"]
        D5 --> D6["Inspect errors"]
        D6 --> D1
    end

    subgraph OBJ["DBBASIC object loop"]
        O1["Edit object or package metadata"] --> O2["Run it"]
        O2 --> O3["Read output, logs, state, errors"]
        O3 --> O4["Fix source or schema metadata"]
        O4 --> O5["Keep versions"]
        O5 --> O1
    end

    O3 -.-> I["Optional integrations: SQL, SQLite, HTTP APIs, AI APIs"]
```

## JSON Object

```python
def GET(request):
    count = int(_state_manager.get("count", 0)) + 1
    _state_manager.set("count", count)
    _logger.info("counter served", count=count)
    return {
        "status": "ok",
        "count": count,
    }
```

Normal dictionaries return JSON.

## HTML Object

```python
def GET(request):
    count = int(_state_manager.get("count", 0)) + 1
    _state_manager.set("count", count)
    _logger.info("home served", count=count, response_type="html")

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DBBASIC Object</title>
</head>
<body>
  <h1>DBBASIC Object</h1>
  <p>This object has been served {count} times.</p>
</body>
</html>
"""

    return {
        "content_type": "text/html; charset=utf-8",
        "body": html,
    }
```

Dicts with `content_type` and `body` become raw HTTP responses. This is the
shape used for pages, generated views, images, and other non-JSON object
responses.

Plain strings also return `text/html; charset=utf-8`. Plain bytes return
`application/octet-stream`.

## HTML Form Object

Forms are how design changes ship without a deploy: the page, the handler, and
the state live in one object. `GET` renders the form; `POST` receives the
submitted fields (form posts from a signed-in browser carry the session cookie,
so `request["_identity"]` identifies the user in both methods):

```python
def GET(request):
    identity = request["_identity"]
    if identity["user_id"] is None:
        return (303, [("Location", "/login?next=/objects/notes_quick")], b"")

    saved = _state_manager.get(f"note:{identity['user_id']}", "")
    html = f"""<!doctype html>
<html lang="en">
<body>
  <h1>Quick note for {identity['user_id']}</h1>
  <form method="post">
    <textarea name="note">{saved}</textarea>
    <button type="submit">Save</button>
  </form>
</body>
</html>"""
    return {"content_type": "text/html; charset=utf-8", "body": html}


def POST(request):
    identity = request["_identity"]
    if identity["user_id"] is None:
        return {"status": 401, "error": "Sign in first"}

    _state_manager.set(f"note:{identity['user_id']}", str(request.get("note", "")))
    _logger.info("note saved", user_id=identity["user_id"])
    return (303, [("Location", "/objects/notes_quick")], b"")
```

Cookie-authenticated form posts are origin-checked by the server (same-site
only), so objects do not need their own CSRF plumbing for basic forms. Records
and schemas are the step up from object state when the data needs listing,
validation, and change history — see the collections sections of
[`http-api-contract.md`](http-api-contract.md).

## Upload Forms

`multipart/form-data` posts (forms with `enctype="multipart/form-data"`) are
parsed for you: text fields arrive as plain payload keys, and each uploaded
file arrives under `request["_files"]` with its content base64-encoded so the
payload survives the subprocess execution boundary:

```python
import base64

def POST(request):
    upload = request["_files"]["document"]
    content = base64.b64decode(upload["content_base64"])
    _logger.info("upload received", filename=upload["filename"], size=upload["size"])
    return {"saved": upload["filename"], "bytes": len(content)}
```

Each `_files` entry has `filename`, `content_type`, `size`, and
`content_base64`. Upload size is bounded by `DBBASIC_MAX_REQUEST_BYTES`.

An object that receives an upload can process it with system tools —
OCR, transcode, thumbnail, extract — by shelling out to binaries like
`tesseract` or `ffmpeg`. See [capability objects](capability-objects.md)
for the subprocess model, worked examples, and the trust boundary.
Store durable uploads through the object file APIs so they inherit
permissions and change history.

## Low-Level Response

When an object needs exact status and headers, return a tuple:

```python
def POST(request):
    return (201, [("Content-Type", "text/plain")], [b"created"])
```

The tuple shape is:

```text
(status, headers, body)
```

`body` may be bytes, text, or a list of bytes/text parts.

## Authoring Rule

Keep each object small enough to inspect, run, log, fix, and version quickly.
The point of DBBASIC is the short loop:

```mermaid
flowchart LR
    A["edit object"] --> B["run"]
    B --> C["read output, logs, state, errors"]
    C --> D["fix"]
    D --> E["keep version"]
    E --> A
```

Objects can call other objects, emit events, handle jobs, serve pages, or expose
APIs, but the first rule is the same: make the running object easy to inspect.

## Public Deployment Safety

Until role, object, and row-level permissions are enforced, do not expose the
full `/objects` API on a public hostname.

For public staging:

- keep `DBBASIC_ENABLE_SOURCE_WRITES=false`
- generate a deployment-specific `DBBASIC_ADMIN_TOKEN` outside the source tree
- bind uvicorn to `127.0.0.1`
- allowlist explicit public object routes in a reverse proxy
- keep object source, state, logs, versions, and object listing private from
  normal public users
