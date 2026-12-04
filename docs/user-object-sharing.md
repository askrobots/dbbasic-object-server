# Sharing A User Object

A user object (`u_<id>_<name>`) belongs to user `<id>`. Until its owner
shares it, only the owner and the operator can reach it; everybody else
gets `404`, the same answer a missing object gets.

This page says how an owner shares an object with other users, what the
other users get, how to hide fields from them, and why it works this way.
It is for operators and for people who write objects.

## In short

- The operator switches sharing on for the box:
  `DBBASIC_ENABLE_USER_OBJECT_SHARING=true`. It is off by default.
- The owner shares one object with one user id at a time. No rule in the
  permission policy is involved, and the owner needs no help from the
  operator.
- A share lets that user **call the object**: by default `GET` only, and
  `POST`, `PUT`, `DELETE` if the owner names them. The user gets what the
  object's code answers and nothing else. They never get the source, the
  stored state, the logs, the files or the versions.
- The object's code sees who is calling (`request["_identity"]`) and decides
  what to answer. That is how fields are hidden.
- The owner takes a share back at any time. It stops working on the next
  request.
- Nothing is shared until an owner shares it. An upgrade opens nothing.

## Walkthrough: an appointment book

Priya (user 1) keeps an appointment book. Her employee (user 2) should see
the day's list, but not the customers' phone numbers.

### 1. Write the object so it decides what each caller sees

```python
import json

OWNER = "1"


def _appointments():
    return json.loads(_state_manager.get("appointments", "[]"))


def GET(request):
    caller = request["_identity"]["user_id"]
    rows = _appointments()
    if caller == OWNER:
        return {"appointments": rows}
    # Anyone else this object is shared with: no phone numbers.
    return {"appointments": [{"dog": row["dog"], "time": row["time"]} for row in rows]}


def POST(request):
    if request["_identity"]["user_id"] != OWNER:
        return {"status_code": 403, "error": "Only the owner adds appointments."}
    rows = _appointments()
    rows.append({"dog": request["dog"], "time": request["time"], "phone": request["phone"]})
    _state_manager.set("appointments", json.dumps(rows))
    return {"added": len(rows)}
```

Write this part first. A share hands the other person whatever your code
returns to them. An object that returns everything to every caller shares
everything.

`request["_identity"]` is set by the server and cannot be forged by the
caller (see [object-authoring.md "Request Identity"](object-authoring.md#request-identity)).
Build the answer from the fields you mean to show, as above. Do not start
from the full row and delete the secret fields: a field you add later would
then be shown until you remember to delete it too.

If your object returns an HTML page, escape everything the other person
can send before you put it into the page (`html.escape(value)`), including
what they sent earlier and you stored. Your own view of your object is not
sandboxed, so a script they managed to store would run in your browser with
your session.

Do not put a hidden value into anything else you return either: an error
message of your own, a count, a link. When your code raises an exception,
the server does not show its text to the other person (they get
`"Execution failed: the object raised an error"` and a correlation id; the
text is in your `?logs=true`), but an error you *return* is an answer like
any other.

### 2. Share it

```http
PUT /objects/u_1_appointments?shares=true
Authorization: Token <priya's token>
Content-Type: application/json

{"user_id": 2}
```

```json
{
  "status": "ok",
  "object_id": "u_1_appointments",
  "sharing_enabled": true,
  "share": {"user_id": "2", "methods": ["GET"], "granted_at": "2026-12-04T10:00:00.000000Z", "granted_by": "1"},
  "shares": [
    {"user_id": "2", "methods": ["GET"], "granted_at": "2026-12-04T10:00:00.000000Z", "granted_by": "1"}
  ]
}
```

User 2 can now `GET /objects/u_1_appointments` and receives the list without
phone numbers. User 3, and a caller who is not signed in, still get `404`.

### 3. Let them do more, or less

`methods` says which of the object's methods the user may call. Sending the
same `user_id` again replaces the list:

```json
{"user_id": 2, "methods": ["GET", "POST"]}
```

| Method | Runs | Shared by default |
| --- | --- | --- |
| `GET` | the object's `GET` | yes |
| `POST` | the object's `POST` | no |
| `PUT` | the object's `PUT` | no |
| `DELETE` | the object's `DELETE` | no |

A method the share does not name answers the user `404`, the same as an
object that is not shared with them at all.

### 4. See who has it, and take it back

```http
GET /objects/u_1_appointments?shares=true
```

answers the current `shares` and a `history` of the last 50 changes to this
object's shares (who shared with whom, who took it back, and when).

```http
DELETE /objects/u_1_appointments?shares=true&user_id=2
```

takes the share away (`"revoked": true`, or `false` when there was none).
The user's next request gets `404`. Destroying the object removes all its
shares, so an object created later under the same name starts unshared.

Use the object's own id in these requests: the one `GET /objects` lists,
which is the name of its source file. `u_01_appointments` reaches the same
object as `u_1_appointments` for its owner, and on a server whose
filesystem ignores upper and lower case so does `u_1_Appointments`. Shares
are kept under the file's own spelling only: any other spelling is refused
here (`400`, naming the right id) and is shared with nobody.

## Reference

### Who may share

The object's owner, and the operator (the admin token, or an admin session
when `DBBASIC_ENABLE_SESSION_ADMIN_GATES` is on). Nobody else:

- A user the object is shared with cannot share it further, cannot change
  their own share and cannot read the share list. Each of those requests
  gets the `404` a stranger gets.
- A user cannot share an object in another user's namespace. Same `404`.
- No rule in the permission policy writes or reads a share. The share list
  is not a collection, so a wide rule cannot reach it.

With permission enforcement on, the owner's request also passes the policy
under the action `share`. The owner fallback allows it, so no rule is
needed; an operator who wants to stop one user sharing can write a deny rule
for `share` naming that user.

### Who can be shared with

One user id per share: a positive whole number, not the owner's own.

Not a role, not an account, not `registered`, not `public`. Those are
refused (`400`). The reasons:

- The owner cannot see who holds a role or belongs to an account, so they
  could not know who they had let in.
- "Everybody signed in" is how the last hole here happened: an operator's
  wide rule reached every user's objects. A share that names one person
  cannot become that.
- A public user object would put code written by a customer on the
  operator's domain for anyone to visit. That is the operator's decision,
  not the customer's; see [Open questions](#open-questions).

The id is not checked against a list of users. The box often has no such
list (users can come from an
[identity source](permissions-model.md#identity-sources)), and refusing ids
that do not exist would tell any signed-in user which ids do. A share to an
id nobody holds is stored and grants nothing until somebody signs in with
that id. So check the id before you share: you are naming a number, not a
person.

An object can be shared with at most 50 users. The 51st is refused (`403`,
`"limit": "user_object_share_grantees"`).

### What a share grants, and what it never grants

A share grants calling the object's methods through:

- `GET` / `POST` / `PUT` / `DELETE /objects/{id}`, and
- a [site route](site-routing.md) that the **owner** (or the operator)
  pointed at the object.

The user's request runs the owner's code, in the owner's sandbox, with the
caller's own `_identity`. It counts against the **owner's** limits
(`DBBASIC_MAX_CONCURRENT_EXECUTIONS_PER_USER`, state and file quotas): the
object and what it stores are the owner's.

A share never grants the following. For each, a user the object is shared
with gets the same `404` as a stranger. The query flags are refused to them
on every method, not only the one that reads the flag:

| Request | Why not |
| --- | --- |
| `?source=true`, `?versions=true`, `?version=N`, `?changes=true`, `?source_changes=true` | the code shows how fields are hidden, and may hold more |
| `?state=true` | the stored data, with every field the code hides |
| `?logs=true`, `?files=true`, `?file=...`, `?metadata=true`, `?schedules=true` | written by the owner's code for the owner |
| `?shares=true` (any method) | a share is not passed on |
| `PUT ?source=true`, `POST {"action": "rollback"}`, `DELETE ?destroy=true` | changing the object is the owner's |
| writing a `site_routes` / `site_hosts` record that names the object | publishing it on a URL is the owner's |

This is the whole reason field hiding works. Every one of those requests
goes around the object's code; the object's code is the only place the
owner's choice about phone numbers lives.

In-process calls are unchanged: user code calling `_runtime.load_object`
gets nothing new from a share.

### What the other person's browser is protected from

A shared object is one person's code answering another person's browser,
on this box's own address, where that other person is signed in. So when a
user object answers anyone who is not its owner (a user it is shared with,
or the operator looking at a customer's object), on `/objects/{id}` and on
a site route alike:

- The response carries `Content-Security-Policy: sandbox` and
  `X-Content-Type-Options: nosniff`. An HTML page is shown, but its scripts
  do not run and it cannot act as the viewer. Without this, a script in the
  owner's page would run with the viewer's session.
- It sets no cookie, and carries no header but `content-type`,
  `cache-control`, `content-language` and `content-disposition`.
- The object is told none of the viewer's cookies (`_cookies` is empty on a
  site route).
- Text from an exception the object raises is not shown to a user it is
  shared with (the operator still sees it).

And for every caller, the owner included:

- Every answer is sent with `Cache-Control: private` (the object's own
  `no-store` or `max-age` is kept; `public` and `s-maxage` are removed) and
  `Vary: Cookie, Authorization`. One address gives each caller a different
  answer, so a cache in front of the box must never keep the owner's answer
  and hand it to someone else.
- A user object can never set the session cookie (`dbbasic_session`), the
  analytics visitor cookie or a cookie named `session_id`, and is never
  told them.
- The request keys the server sets (`_identity`, and on a site route `_path`
  and `_cookies`) cannot be supplied by the caller: `_path`, `_cookies`,
  `_headers` and `_raw_body` sent in a request to a user object are
  dropped.

A shared object is therefore good for data (JSON) and for plain pages. A
page that needs its own JavaScript works for its owner only.

**Changed for the operator:** before this, the operator opening a
customer's HTML object saw it run its scripts, with the operator's own
session. It is now sandboxed like any other non-owner view.

### Hiding fields

There is no field list on a share. The object decides, from
`request["_identity"]`, as in the walkthrough. That is deliberate:

- The server cannot know which keys of an object's answer are sensitive. An
  object returns any shape it likes (a list, nested rows, an HTML page), so
  a list of field names on the share would miss whatever it did not match,
  and would fail open.
- The collection API already has server-side field rules (`denied_fields`,
  see [permissions-model.md "Row And Field Rules"](permissions-model.md#row-and-field-rules))
  because records have a declared schema. Data that needs that guarantee
  belongs in a collection.

What the server does guarantee is the other half: a user the object is
shared with can only get what the code returns to them, because every way
around the code is closed (the table above).

### The same answer on every route

| Caller | `/objects/{id}` | Owner's site route | `POST /permissions/check` |
| --- | --- | --- | --- |
| Owner, operator | as before | as before | as before |
| Shared with, method named | the object's answer | the object's answer | `allowed`, reason `shared by the object's owner` |
| Shared with, method not named | `404` | `404` | `not_found` (`404`) |
| Anyone else | `404` | `404` | `not_found` (`404`) |

The `404` is byte for byte the one a missing object gets
(`"Object not found: <id>"`). It is decided from the object's id and the
owner's share list, before any object file is read, so neither the answer
nor how long it takes says whether the object exists.

`POST /permissions/check` takes an optional `"method"` (`GET`, `POST`, `PUT`
or `DELETE`) beside `object_id`. With it, the answer is the one that call
would get. Without it, the answer is for the `action` alone: `GET` and
`POST` are both checked as `execute`, so a `GET`-only share answers
`allowed` for `execute`. Send `method` when the difference matters.

### The operator's policy

- **It cannot open a user object.** A collection rule, a rule naming no
  resource (`registered` may read and execute everything), an access mode
  (`public`, `registered`, `subscription`): none of them reaches a user
  object for anyone but its owner. That has not changed.
- **A rule naming the object's id does not share it either.**
  `allow user:2 execute object_id=u_1_appointments` is still read by the
  permission engine for in-process callers, and still opens no route. Saving
  such a rule now returns a warning that says so and points here. The
  operator shares an object the same way the owner does, with
  `PUT /objects/{id}?shares=true`.
- **It can refuse.** With enforcement on, a call through a share is judged by
  the policy like any other, and deny rules win. `deny user:2 execute
  object_id=u_1_appointments` stops user 2 (`403`) whatever the owner shared.
- **It records.** With the permission audit on, each call through a share is
  an audit row with the reason `shared by the object's owner`.

### Listing

`GET /objects`:

- for a user, includes the objects shared with them, each with
  `"shared_methods": ["GET"]` and the owner's id in `"owner"`;
- for an owner, adds `"shared_with": ["2"]` to each of their objects that is
  shared;
- for the operator, adds `"shared_with"` to every shared user object.

Objects with no share look exactly as before.

### Records and files on disk

| Path under the data directory | Holds |
| --- | --- |
| `object_shares/owners/<owner id>.json` | that owner's shares: object, user id, methods, when, by whom |
| `object_shares/audit/<owner id>.jsonl` | one row per share of that owner's objects made, changed or taken back; the newest 1000 rows per owner are kept, so one owner cannot push out another's history |

Audit rows carry `timestamp`, `event` (`grant`, `revoke`,
`object_destroyed`), `object_id`, `owner_user_id`, `user_id`, `methods`,
`actor` (the owner's user id, or `operator`) and the request's
`correlation_id`.

A share file that is missing, unreadable or not in the expected shape
shares nothing. A write never replaces a file it could not read (`500`,
nothing changed), so a damaged file is repaired by hand or removed, not
silently emptied.

### Switching it off

`DBBASIC_ENABLE_USER_OBJECT_SHARING` unset or `false`:

- no share is honoured: every route answers as if none existed;
- nothing can be shared: `PUT ?shares=true` is not a share route, and the
  `shares` key is passed to the object like any other, exactly as before
  sharing was added;
- the owner and the operator can still read the list
  (`GET ?shares=true`, with `"sharing_enabled": false`) and take shares
  back (`DELETE ?shares=true&user_id=N`).

Stored shares are kept while it is off and work again when it is switched
back on, which is why reading and revoking stay available. Destroying an
object removes its shares either way.

On a **user** object, `GET` and `DELETE` with `?shares=true` are always the
share list, and with sharing on so is `PUT`; they do not reach the object's
code. A system object's `shares` query key is never touched.

### Upgrading

Nothing opens. The switch is off by default; with it on, an object is
shared only after its owner or the operator shares it. A policy rule that
names a user object behaves as it did before (it opens no route), and now
warns when the policy is saved.

Three things change on every box, whatever the switch says (see
[What the other person's browser is protected from](#what-the-other-persons-browser-is-protected-from)):

- The operator viewing a user object gets the sandboxed response: no
  script runs, no cookie is set.
- A user object can no longer set `dbbasic_session`, the visitor cookie or
  `session_id`, and is no longer told a `session_id` cookie; `_path`,
  `_cookies`, `_headers` and `_raw_body` sent by the caller to a user
  object are dropped.
- Every user object answer carries `Cache-Control: private` and
  `Vary: Cookie, Authorization`; an object that asked for `public` or
  `s-maxage` caching no longer gets it.
- `GET` and `DELETE /objects/u_<id>_<name>?shares=true` are the share list
  for the owner and the operator, even with sharing off.
- One refusal message: a `site_routes` / `site_hosts` record that names an
  object its writer may not publish now says
  `"... which you may not put on a URL ..."`. The status (`403`), `code`
  and `field` are the same.

## Why this design

### Decisions

1. **The owner shares, without the operator.** The object is the owner's
   data. The operator can already read it and can share it too, but is not
   required.
2. **Shares live in their own store, outside the policy and outside
   collections.** The owner rule is not a policy decision (it holds with
   enforcement off), so its one exception is not either.
3. **Named users only.**
4. **A share grants the object's answers, not the object.** `GET` by
   default.
5. **Field hiding is the object's job; closing every way around the object
   is the server's.**
6. **Off by default.**

### Alternatives rejected

- **Policy rules naming the object's id** (what the docs used to describe).
  Only the operator can save the policy, so an owner could never share
  anything herself. Letting owners add rules to the policy would put
  customer-written rules into the one document the operator reviews, and
  through the save checks, the warnings and DRON, which are built for an
  operator's rules. And it would do nothing on a box without enforcement,
  where the owner rule still applies.
- **The `record_shares` collection and `/api/share`** (the `app-share`
  package). It already does "owner shares a record with a user". But it is
  an optional package, and it is a collection: on a box whose operator wrote
  a wide rule, any signed-in user could write a grant row for any object,
  and read everybody's grants. That is the hole this design must not
  reopen.
- **A grants collection like `project_access`.** The same weakness, and
  "only the owner of the object may write the grant" is not something a row
  filter can check.
- **Sharing with roles, accounts, `registered` or `public`.** See
  [Who can be shared with](#who-can-be-shared-with).
- **Sharing read access to state or source.** State holds every field. A
  share of state cannot hide phone numbers.
- **A field list on the share, applied by the server to the object's
  answer.** It fails open on any answer shape it does not understand.
- **Letting a user the object is shared with write a site route to it.** It
  would not open the object to anyone new (each request through a route is
  judged again), but it lets someone else choose where the owner's object
  appears. Publishing stays with the owner.
- **Checking that the user id exists.** It would tell callers which user
  ids exist.

## Open questions

These are choices with a real downside either way. The conservative answer
is what is built.

1. **Should sharing be on by default?** It is off. On would mean owners on
   boxes that already allow user objects can share after an upgrade without
   the operator doing anything.
2. **Public or all-signed-in shares.** Not built. A user may want a public
   page; that makes the operator the host of customer-written pages on its
   own domain. If wanted, it should be a separate operator switch, and
   probably a per-user allowance.
3. **Who pays for a shared object's use.** Calls through a share count
   against the owner's concurrency limit and quotas. A user the object is
   shared with can therefore use up the owner's three concurrent runs. The
   owner can take the share back; there is no per-grantee limit.
4. **Sharing by role or account inside one customer** ("everyone at my
   company"). Not built: it needs the owner to be able to see who is in the
   group.
5. **Shared pages that run their own JavaScript.** Not possible: a user
   object's page is sandboxed for everyone but its owner, because it is
   served from the box's own address. Allowing it safely needs each user's
   objects on an address of their own (a subdomain per user), which is a
   deployment decision.
