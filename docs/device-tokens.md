# Device tokens

A device token (`ddt_...`) is a secret that lets one device update one DNS
name and nothing else. It is meant for a dynamic DNS client: a router, a
small computer at home, `ddclient`. The client presents the token on every
update, and the object that handles the update (for example the app-dns
package's `PUT /v1/devices/{name}`, `POST /v1/devices/{name}/heartbeat` and
dyndns2 `/nic/update` routes) learns which name the token was issued for.

Those routes (`/v1/devices/...` and `/nic/update`) come from the DNS app
package, not from the core server; a box without that package installed has
no such routes. What the core server provides is the token itself: issuing and
revoking `ddt_...` tokens, recognising one on any request, and handing the
object that handles it the bound name (`_identity.device`, described below).
What the routes do with the name, such as updating a DNS record, is the
package's code.

A device token is deliberately weaker than a user's session or API key. A
router's configuration leaks more easily than a laptop, and a leaked device
token must not be its owner.

## What a device token is

- **Text:** `ddt_` followed by 32 characters of lowercase base32 (`a-z`,
  `2-7`), no padding: 160 random bits.
- **Bound to one name.** The name is a fully qualified domain name. On issue
  and on every check it is normalised the same way: surrounding space
  removed, lowercased, a trailing dot dropped. Each label must be 1-63
  characters of `a-z`, `0-9` and `-`, with no hyphen at either end; a name
  needs at least two labels and at most 253 characters. So `Den.Example.NET.`
  and `den.example.net` are the same name. A refusal (`400`) names the label
  that broke the rule (cut to 24 characters), its length when it is too long,
  and the rule.
- **ASCII only.** An internationalised name must be given in its A-label
  (`xn--`) form, for example `xn--bcher-kva.example`, not `bücher.example`
  (400 otherwise). The server does not convert: Python's IDNA codec follows
  IDNA 2003, which turns `straße.de` into `strasse.de` and drops some
  characters, so a converted name could be a different real domain than the
  one a registry means. Every `xn--` label must be valid punycode that
  encodes back to exactly itself.
- **One active token per name.** Issuing a token for a name that already has
  one revokes the old token at once. There is no grace period: update the
  device, then rotate.
- **Anonymous rights.** A device token authenticates as nobody: no user id,
  no account, no roles. Everywhere in the permission engine it has exactly
  the rights an anonymous caller has. What it adds is one fact the server
  vouches for, the name.

## How a device presents it

Either way works:

```http
Authorization: Bearer ddt_abcdefghijklmnopqrstuvwxyz234567
```

```http
Authorization: Basic <base64 of "anything:ddt_abcdefghijklmnopqrstuvwxyz234567">
```

With HTTP Basic (what dyndns2 clients send) the password is the token and the
user name is ignored. A Basic password that does not start with `ddt_` is not
a device token and is handled exactly as before (WebDAV reads its own API
key from Basic; nothing else reads Basic).

## What the object sees

The object receives the usual server-controlled `_identity`, with one extra
key:

```python
{
    "user_id": None,
    "account_id": None,
    "roles": [],
    "subscriptions": [],
    "auth_method": "device_token",
    "device": {"name": "den.example.net"},
}
```

`device` is present only for a device-token caller. It cannot be forged:

- the server replaces the whole `_identity` before the object runs, so a
  request body or query string cannot supply one;
- when user code calls another object, the callee gets the `_identity` of
  the request that started the chain (`object_sandbox`), never one the code
  chooses;
- a stored schedule or queue payload carries no `_identity` at all
  (`object_daemon`).

An object that updates a DNS record should check that the name in the path
or query equals `request["_identity"]["device"]["name"]`, and refuse
otherwise.

## What the server does with a bad token

A request that carries anything starting with `ddt_` (as a Bearer/Token
credential or a Basic password; case and surrounding space ignored) is
checked before any route or object runs.

- **Unknown, revoked or malformed: 401** with `code: device_token_invalid`
  and the same message for all three. The request never falls back to
  anonymous, enforcement on or off.
- **A header that seems to carry a device token in a form no credential can
  be read from** (a tab after `Bearer`, space before it, Basic base64
  without padding or in the URL-safe alphabet): also 401. `ddt_` counts when
  it starts the header or a credential in it (after a space, `:`, `=` or
  `,`), in any case, also inside Basic's base64. Every part of the header is
  also read as base64 (any scheme or none, padded or not, either alphabet):
  inside a Basic credential the same rule applies to the decoded
  `name:password`, anywhere else (`Bearer`, `Token`, `Digest`, no scheme) a
  decoded match counts only as a whole token, `ddt_` and its 32 characters.
  So a random API key or session whose bytes happen to spell `ddt_` is not
  refused, and a wrapped token still is. A token in a cookie or the query
  string is ignored.
- **The token store cannot be read: 503**, never anonymous.
- **A device token never leaves the box.** It is never looked up as a
  session and never forwarded to a configured identity source
  (`DBBASIC_IDENTITY_VERIFY_URL`), valid or not.
- **Failures are rate-limited per client address** (the same `_client_ip`
  objects see). After `DBBASIC_DEVICE_TOKEN_FAILURE_LIMIT` failures (default
  20) within `DBBASIC_DEVICE_TOKEN_FAILURE_WINDOW_SECONDS` (default 900),
  every further failure from that address is answered 429 with
  `Retry-After` until the window has passed. A good token always passes,
  whatever its address has done: behind NAT or CGNAT one attacker must not
  lock out every device. Requests without a device token are not affected.
  The limiter fails closed: if its storage under `ratelimit/` cannot be
  used, a failed attempt gets 429. A value that
  is not a positive number means the default; the limit cannot be switched
  off.
- **Every failure is logged** as an `auth` ops row (`GET /admin/ops?kind=auth`):
  `event: device_token_refused`, `identifier` the client address, `label`
  `reason=<unknown|revoked|malformed> hash=<8 hex>`. A client held at 429 is
  one `device_token_rate_limited` row a minute per address. No row holds the
  token or its full hash: at most the first 8 hex characters of the hash.

## Issuing, listing and revoking

```http
POST /admin/device-tokens
Content-Type: application/json

{"name": "den.example.net"}
```

answers 201 with the raw token. This is the only time it is shown; only its
hash is stored.

```json
{"status": "ok", "token": "ddt_...", "rotated": false, "name": "den.example.net",
 "owner_user_id": "7", "created_at": "2026-12-04T10:00:00Z", "last_used_at": null, "seq": 1}
```

```http
GET /admin/device-tokens
DELETE /admin/device-tokens/den.example.net
```

`GET` lists active tokens (name, owner, created, last used; never a token or
a hash). `DELETE` revokes the name's active token; a name with no active
token is 404.

Who may call them:

- **The admin token, or an admin session** (with
  `DBBASIC_ENABLE_SESSION_ADMIN_GATES`, as for every `/admin` route): every
  name.
- **A signed-in user** (a session, an API key or an identity source):
  by default, list and revoke names they own, but **not issue**. Until
  app-dns decides who owns a name, issuing is the operator's job: a
  signed-in user's `POST` is always `403` with the same message, whatever the
  name (free, taken or malformed), so it can't be used to claim a name or to
  find out which names exist. `DBBASIC_DEVICE_TOKENS_USER_ISSUE=true` brings
  back the first-issuer rule below, with its known weaknesses: any signed-in
  user can claim any free name, and can tell taken names from free ones.
  With that setting on, a user manages only names they own. For now a
  user owns a name when they were the first to issue a token for it; an
  admin rotating or revoking it does not change that, and a name the admin
  token issued first belongs to no user. Another user's name is not listed,
  revoking it is the same 404 as a name with no token, and issuing for it is
  403. (Issuing for a free name claims it, so that 403 does say the name is
  taken.) With `DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names` ownership comes from the
  `dns_names` collection instead (see below); the check is one function,
  `_may_manage_device_name` in `object_server.py`.
- **A device token: never**, valid or not (403).

**First-issuer ownership is temporary, and off by default.** It stands in
until app-dns decides who owns a name (its `dns_names` collection); then
the first issuer will no longer own a name just by issuing first.

A user may hold at most `DBBASIC_DEVICE_TOKENS_PER_USER` active names
(default 100; a value that is not a positive number is the default).
Rotating a name they already hold does not count again; a new name past the
cap is 409 until they revoke one. The admin gate is exempt.

Every issue and revoke is an `auth` ops row: `device_token_issued` or
`device_token_revoked`, with `identifier` the name, `user_id` who did it
(`admin_token` for the token), the time, and `label` `hash=<8 hex>` (and
`revoked=<8 hex>` when an issue rotated an older token out).

## Name ownership from dns_names

`DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names` makes the DNS app's `dns_names`
collection decide who owns a device name. It is off by default: a server
without the DNS app behaves exactly as described above. The collection's
contract is two fields: `fqdn` (unique, stored lowercase without a trailing
dot) and `owner_id` (a user id as text; empty means unassigned). Names are
normalised as for a token before they are compared. Any other non-empty value
of the setting is refused at startup, and read as ON until then.

With the mode on:

- **Managing.** `_may_manage_device_name` is the one decision. A signed-in
  user may issue, rotate and revoke a name only when a `dns_names` row exists
  for it and its `owner_id` is non-empty and equals their user id. This
  replaces both `DBBASIC_DEVICE_TOKENS_USER_ISSUE` and first-issuer
  ownership. A user's `GET /admin/device-tokens` lists only names whose row
  they own. The admin gate may list and revoke any name, but issuing needs a
  row (otherwise 404 saying so; a malformed name is still 400).
- **One refusal.** For a signed-in user, an unknown name, someone else's, an
  unassigned one, a malformed one and a name with no token to revoke all get
  the same `404` and the same body (`No such device name`) on issue and
  revoke, so names cannot be probed. The per-user cap
  (`DBBASIC_DEVICE_TOKENS_PER_USER`) still applies, to names the user owns.
- **Every authentication.** `_device_token_may_authenticate` also requires the
  row to exist, and, for a token a user issued, its `owner_id` to still equal
  that user. A token the admin issued needs only the row, so it keeps working
  when an owner is assigned or changed. A token that fails is refused exactly
  as a revoked one (401 `device_token_invalid`, counted toward the per-IP
  failure limit), marked revoked in the store, and logged as a
  `device_token_revoked` ops row with `label` `reason=dns_names_row_gone` or
  `reason=dns_names_owner_changed`. A token records who issued it, not the
  name's first issuer, while the mode is on. The check is done once per
  request, with one lookup in `dns_names` through the normal records path:
  an indexed read validated against the file on every call, so a deleted or
  reassigned row is seen on the next request with nothing to invalidate.
- **Fail closed.** If `dns_names` cannot be read (missing collection, damaged
  file, an I/O error, two rows for one fqdn) every management call and every
  device-token request is refused with 503 (`dns_names_unavailable`, or the
  identity-store 503 for a device request), and a `dns_names_unreadable` ops
  row (at most one a minute per place) names the error class. A token is not
  marked revoked on a failed read.
- **Sweep.** At server start with the mode on, every active token whose name
  has no row, or whose user owner no longer matches, is revoked, each with
  the `device_token_revoked` row above. It is idempotent and runs at every
  start; if `dns_names` cannot be read it revokes nothing.

**What this trusts.** The mode is only as strong as the DNS app's rules for
`dns_names`. Anyone who may create a row or write `owner_id` there can take
over any name: the server believes the collection. The app must keep `fqdn`
unique and normalised, and must forbid renaming it (a rename is a new name:
delete and create). A token is tied to the row it was issued under (its row
`id`, stored in the token store's `dns_row_id` column), so deleting a row and
creating another for the same name ends the token. A token issued before the
mode was on has no row id and is judged by the fqdn and owner alone.

**"Row gone" needs a healthy read.** Revoking is permanent and replicates, so
a token is revoked only when `dns_names` was read positively: the records file
exists, its header has `fqdn`, quotes balance, and the line count matches
the row count. Anything else is the fail-closed refusal above, never a
revoke. A records file only has the columns some row has used, so no
`owner_id` column means no name has an owner yet: the admin issues and
admin-issued tokens work as usual, and no signed-in user owns anything. A
token a user issued is the one exception: it means some row once had an
owner, so a missing `owner_id` column then is treated as damage (refused,
not revoked). The startup sweep also holds (nothing revoked, a
`device_token_sweep_held` ops row) when `dns_names` has no rows while tokens
are active, or when it would revoke more than half of the active tokens;
`DBBASIC_DEVICE_NAME_SWEEP_FORCE=true` lets it proceed. A user's revoke asks
`dns_names` before it looks at the token store, so a name with token history
answers like one without, even during an outage. A user's list leaves out
tokens another user issued before the name changed hands.

## Tokens across promotion

Only with `@device_tokens` named in `DBBASIC_REPLICATION_COLLECTIONS` does the
token store replicate ([replication.md](replication.md)). If it is not named,
a follower has no tokens and a promoted box starts with none of the old
primary's: every device must be issued a new one.

With it named:

- **What copies.** Each issue and revoke is one journal entry carrying the
  token's hash, name, owner, `created_at` and `revoked_at`: never the raw
  token, and never `last_used_at` (so a follower's `last_used_at` is its own,
  and on a follower a token's use is not recorded at all). A device's
  rotation (issuing a second token for a name, which revokes the first) is one
  write of several entries and is promoted whole or not at all.
- **On a follower** a device token authenticates only while the copy is
  fresh. Before the first good pull, while the pull is `diverged` or
  `schema_mismatch`, and once the last good pull is older than
  `DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS` (default 900), a device token is
  answered `503` with `Retry-After`, never trusted: a token revoked on the
  primary stops working on a follower only once a pull has copied the revoke.
  A follower cannot issue or revoke a token (`409`), and a token the
  `dns_names` check would revoke is refused `401` there and revoked by the
  primary.
- **After promotion** the new primary holds every token the old one had
  replicated. A token that was active stays active; one revoked (or rotated
  out) stays revoked; the devices keep working with the tokens they hold.
  Nothing re-issues. A revoked token is never made active again by a copy.
- **Revocations the new primary never received.** If the old primary revoked a
  token after the last entry the new primary copied, that token is **still
  active on the new primary**. The old primary's set-aside names such
  revocations (`device_token_revocations` in `GET /admin/replication` on the
  fenced box). Revoke those names on the new primary
  (`DELETE /admin/device-tokens/<name>`) yourself, as soon as the old box is
  readable; until then a token you meant to be dead works. The same goes for a
  token issued on the old primary only in its tail: it is in the set-aside,
  and the device holding it must be issued a new token on the new primary.
- **On the fenced old primary** no device token authenticates at all, whatever
  its state.
- **Replication keys are not device tokens.** A `drk_` key is per box, never
  replicates, and is not on the new primary: issue the new primary's own keys
  for the boxes that will follow it ([replication.md](replication.md#promoting-a-follower-the-runbook)).

## Storage

`identity/device_tokens.tsv` under the data directory, owner-only (`0600`),
written atomically under a file lock, and, like the rest of `identity/`,
left out of portable backups. Columns: `seq`, `token_hash` (`sha256:<hex>`),
`name`, `owner_user_id`, `created_at`, `last_used_at`, `revoked_at`.

- Revoked rows are kept as tombstones.
- `seq` is a per-store number bumped on every change (issue, revoke,
  last-used). It is local to this box.
- `last_used_at` is written at most once an hour per token.
- With replication on and `@device_tokens` named in
  `DBBASIC_REPLICATION_COLLECTIONS`, every issue and revoke is also written to
  the replication journal: the hash, name, owner, `created_at` and
  `revoked_at` of each changed row, never the raw token, `last_used_at` or
  `seq` (see `docs/durability-and-recovery.md`).

There is nothing to do on upgrade: the file is created by the first issue.
