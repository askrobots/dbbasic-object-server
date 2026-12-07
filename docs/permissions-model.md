# Permissions Model

DBBASIC permissions are a server-side primitive. Scroll can edit, preview, and
explain rules, but the object server must make the final allow/deny decision.

Many web frameworks treat permissions as something each app has to rediscover:
blog visibility, admin-only pages, intranet roles, or social-app follows. Those
cases matter, but they are not enough for a general business platform.

DBBASIC needs object-level permissions that can model SaaS, customer portals,
employee roles, contractors, paid content, shared workspaces, internal admin
tools, and AI-generated app surfaces with the same small set of primitives.
Getting this right means most apps need less custom permission code.

The model needs to cover the common app cases without forcing every object into
one framework shape:

- public visitors
- signed-in users
- paid subscribers
- temporary paid access
- admins and employees
- customer accounts with their own employees
- object owners
- users or accounts an owner shared with
- per-row and per-field restrictions

Permissions decide who may *call* an object. What the object's code may then
*do* is a separate boundary: user-namespace objects (`u_<uid>_*`) run in a
Landlock-sandboxed worker, as a separate OS user that owns nothing, that
cannot read secrets, files, other users' data or the network, nor change or
inspect other users' files, and reaches its own state, logs and files only through
proxies the server checks. See
[runtime-contract.md "User Object Isolation"](runtime-contract.md#user-object-isolation).
A system object that user code calls runs with the identity of the original
request, never one the user code supplied.

## Decision Shape

The core API is:

```python
check_permission(subject, action, policy, collection=None, object_id=None, record=None)
```

It returns:

```python
PermissionDecision(
    allowed=True/False,
    reason="...",
    code="allowed|authentication_required|payment_required|forbidden",
    http_status=200|401|402|403,
    row_filter={...},
)
```

Anonymous callers can see two different codes, on purpose. A decision the
policy makes (anonymous `POST` to a collection with no create rule for
anonymous) is `403`: the server knows who you are (nobody) and the rules say
no. A route that is the operator's, such as `GET /schemas`, is gated on a
credential, so a request without one is `401`: present the admin token. Both
deny; the code tells you whether to look at the policy or at the credential.
Neither was loosened to produce this.

When a list/query request has a row filter but no specific record, the decision
can return `allowed=True` with the row filter attached. No caller applies that
filter itself: every route that returns rows asks the engine again for each row
before it returns it (see "Require rules and reads" below for the list), so a
filtered allow, a filtered deny and a require rule are all judged on the row.

```mermaid
flowchart TD
    A["request"] --> B["identify subject"]
    B --> C["load policy"]
    C --> D{"admin role?"}
    D -- yes --> Z["allow"]
    D -- no --> E{"explicit deny matches?"}
    E -- yes --> Y["deny with reason"]
    E -- no --> R{"a require rule the row does not meet?"}
    R -- yes --> Y
    R -- no --> F{"access mode allows?"}
    F -- yes --> Z
    F -- no --> G{"allow rule matches?"}
    G -- yes --> H["allow with optional row/field filters"]
    G -- no --> I{"owner fallback?"}
    I -- yes --> J{"switched off by an owner_fallback rule?"}
    J -- no --> Z
    J -- yes --> Y
    I -- no --> Y
```

Every decision can also carry a trace of how it was reached:
`evaluate_permission(...)` takes the same arguments as `check_permission`,
returns the same decision (both run one engine), and with `trace=True` (its
default) adds each step above that was consulted and the rule that decided.
For the rules a step passed over before it decided, it gives the first test
each one failed; the engine stops at the first rule that matches, so later
rules are not consulted, and rules for other actions or resources are only
counted, not listed. When no step allows, the access mode's step reads
`refused`. A rule
is named by a stable id, `<source>:<12 hex digits>`: the source is the rule's
package, or `policy` for a rule an operator wrote, and the digits are the
start of a SHA-256 of the source and the rule's content without its `reason`
(the content the installer compares when it skips a duplicate). Adding,
removing or reordering other rules does not change a rule's id, rewording its
reason does not either, and the id holds nothing from any record. Whether
the box skips a stored allow as wider than written (`not_applied`, see
"Not applying an allow that is wider than written") is not part of the id:
that is the box's verdict on the rule, not the rule, so both forms have one
id and the trace says the rule was skipped. `check_permission` builds no
trace. The trace names rules, their principals and whether a record matched
a rule's filter, so only the operator may see it: `POST /permissions/why`
serves it behind the admin gate (see "Asking why (owner decision A7)"). A trace also says how the policy's rules
combined (`combining`, today always `legacy`), and it has a `require` step
only when the policy holds a require rule: a refusal by one names that rule as
the one deciding step, and a require the row meets is listed as passed over
(`row_filter_holds`), or as waiting for a row (`row_filter_needs_record`) when
the question has no record.

## Persistence And API

The current public server stores the active policy as:

```text
data/permissions/policy.json
```

If the file does not exist, the server uses a conservative default:

```json
{
  "access_mode": "role_based",
  "roles": {},
  "user_roles": {},
  "rules": [],
  "admin_roles": ["admin", "superuser"]
}
```

That default has no allow grants. With enforcement on it is enforced as
deny-all: every non-admin request is refused, the admin token still works,
and `/permissions/status` warns until a real policy is written (by you, or by
installing packages). `object_permission_store.starter_policy_payload()`
returns the documented starter policy for a fresh deployment: anonymous
visitors can execute the public pages (`site_home`, `system_dashboard`,
`system_write_probe`) and read the `dbbasic_probe` demo records; signed-in
users can write probe records; admin-role subjects bypass rules. It grants a
signed-in user nothing else: what they can read and run is what the
installed packages' rules (and your own, written per collection or object)
give them. Install it with the policy endpoint:

```bash
python3 -c "import json, object_permission_store as s; print(json.dumps({'policy': s.starter_policy_payload()}))" \
  | curl -s -X PUT https://your-host/permissions/policy \
      -H "Authorization: Token <admin-token>" \
      -H "Content-Type: application/json" --data-binary @-
```

Then edit grants per app instead of widening the starter rules in place. Run
audit mode before enforcement to see what live traffic would be denied.

### A wide rule left over from an older starter policy

Until 2026-11-29 the starter policy also carried

```json
{"effect": "allow", "principal": "registered", "actions": ["read", "execute"],
 "reason": "signed-in users can read and run objects"}
```

with no collection and no object_id. A rule that names no resource matches
every resource, and the engine returns the first allow rule that matches
without comparing it with the others, so on a box that started from that
policy every signed-in account could run every object (the billing runner,
recurring journals, sweepers, every hook, generators a package restricts to a
role) and read every collection, and the row filters packages ship on
`wallets`, `notes` and the rest decided nothing. With open signup,
"signed-in" means anyone with an email address.

Such a rule no longer reaches another user's own objects (`u_<id>_<name>`):
for a user object, an allow rule naming no collection and no `object_id` is
kept for the owner only, as an allow rule naming a collection is dropped
for everyone (see [Sharing](#sharing)). Everything else it grants, it still
grants.

New boxes no longer get it. **An existing box still has it**, and nothing
removes it for you: it carries no `package` tag, so a package upgrade's
retraction never touches it, and the server will not delete an operator's rule
on its own. It is made visible instead:

- `GET /permissions/unshipped` lists it (state `operator`) with a `wide` line
  saying what it grants, and `wide_rules` lists every wide rule in the policy
  (an allow for `registered` or `public` with no `collection` and no
  `object_id`), whoever it is tagged for;
- the startup log prints one `[dbbasic] WIDE permission rule #N ...` line per
  such rule when permission checks are on.

To remove it: read the policy, drop the rule at the `index` the report gives,
and write the policy back. Take the policy as it is, do not retype it.

```bash
curl -s https://your-host/permissions/policy -H "Authorization: Token $TOKEN" \
  | python3 -c '
import json, sys
policy = json.load(sys.stdin)["policy"]
policy["rules"] = [r for r in policy["rules"]
                   if not (r["effect"] == "allow" and r["principal"] in ("registered", "public")
                           and not r.get("collection") and not r.get("object_id"))]
print(json.dumps({"policy": policy}))' \
  | curl -s -X PUT https://your-host/permissions/policy \
      -H "Authorization: Token $TOKEN" -H "Content-Type: application/json" --data-binary @-
```

Before you do, run audit mode (or read `GET /permissions/audit`) to see
whether anything you rely on was only reachable through it. Packages ship the
grants their own pages need; a page or action no package grants and your users
must reach needs a rule of your own naming that object or collection. The
changed policy takes effect without a restart.

The policy endpoints are still admin-gated while broader login, account
management, and permission editing mature:

```http
GET /permissions/policy
Authorization: Token <token>
```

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
    "rules": []
  }
}
```

### Saving a policy is checked; reading one is not

A save (`PUT /permissions/policy`, or `object_permission_store.replace_policy`
from a shell, which is how the starter policy is installed) is held to DRON
(`dron/dron-policy.schema.json`, docs/dron.md), the same check a package's
`rules.json` gets at install. Before anything is written it refuses:

- a key it does not know, on the policy or on a rule, with the closest
  spelling (`unknown key 'rowfilter' (did you mean 'row_filter'?)`): the
  engine would drop it, and a dropped `row_filter` turns "each user their own
  rows" into "every row";
- an effect, action, principal, row-filter operator or `$`-variable that is not
  one, a `valid_from`/`expires_at` that does not parse, and any value of the
  wrong type the engine would quietly coerce (a number for a collection or a
  role, a role listed twice, an `access_mode` left null).

The answer is a `400` naming every mistake by rule index, package tag and key
(`problems` in the body). Rules the stored policy already holds, as the engine
reads them, are not judged again: a save is not refused over rules you did not
just write, so `GET /permissions/policy` then `PUT` of the same document
saves, including on a box that carries rules from an older release, with one
exception below: a serious mistake in the stored file must be fixed in the
save that would otherwise write it back.

The stored file is different. A policy written by hand on disk, or left by an
older release, is read exactly as before: **nothing is refused and no decision
changes on upgrade** (unless you turn on the setting described under "Not
applying an allow that is wider than written" below). Instead each mistake is
reported, with what the engine is
doing with it today and how to fix it:

- an `/admin/status` alert ("Permission policy file has N mistake(s) that let
  it allow MORE than written: rule 3 (package app-notes) key 'rowfilter': the
  engine ignores this key, so this allow applies to every row ...");
- `policy.findings` in `GET /permissions/status`, one entry per mistake
  (`index`, `package`, `key`, `message`, `today`, `fix`, `serious`, and
  `applied` on a serious one about an allow rule), and a warning for each
  serious one;
- `findings` in `GET /permissions/unshipped`;
- a `[dbbasic] SERIOUS permission policy mistake, rule N key ...` startup
  line per mistake while permission checks are on;
- `findings` in a restore's policy-difference preview, for the file the
  restore would put back.

The `/admin/status` alert for a serious mistake ends "These rules ARE in
effect right now, as the engine reads them and not as written ...": a
widened allow is applied in full, and a deny that cannot apply protects
nothing, until you fix and save the policy (or switch on the fail-closed
setting below, which stops applying the widened allows).

A refusal under `role_based` says what was checked: `403 no matching role rule
for delete on collection orders` (or `... on object <id>`). It repeats only what
the caller asked about, so a misspelt collection shows; it never names a rule,
a role, a reason or anyone else's data, for an admin or anyone else.

**Warnings.** A policy can save, work and still not be what you meant. Saving
it is never refused for these; they are `kind: "warning"` findings (never
`serious`, no alert, no decision changes), returned as `warnings` in the
`PUT /permissions/policy` answer and listed in `policy.findings` of
`GET /permissions/status` and in the startup log (`[dbbasic] Permission policy
warning, ...`):

- a write for everyone: an allow of `create`, `update` or `delete` (or `*`) to
  `registered` or `public` on a collection with no `row_filter` and no
  `object_id` ("every signed-in user can delete every row of orders; the rule
  has no row_filter");
- a rule naming a collection that does not exist (no schema, no records, no
  object), with a did-you-mean; a deny on a misspelt name protects nothing. A
  collection created later clears it;
- a role no user holds and nothing else mentions: a `role:` principal that is
  not in `roles`, `user_roles` or held by any identity user, or a `user_roles`
  entry no rule names and no user holds otherwise, with a did-you-mean;
- two rules that read exactly the same;
- a `row_filter` on a field the collection does not have (`customer_idd` for
  `customer_id`), with a did-you-mean. No row has the field, so every row is
  tested as if it were blank there: an allow matches nobody's rows and a deny
  protects nothing. Checked for a collection whose schema declares fields; a
  column its records already hold counts as a field;
- rules that do not fit together: a read, update or delete rule decides whose
  row it is by a field (`"row_filter": {"customer_id": "$user_id"}`, or
  `$account_id`), and a create rule for the same principal, or for
  `registered` or `public`, does not check that field. Each rule is reasonable
  alone. Together, any of those callers can create a row naming another user,
  and it appears among that user's rows. The warning names both rules and the
  fix, which is the same `row_filter` on the create rule: a create that names
  somebody else is then refused with `403`. A create given to a different role
  (staff entering rows for customers) or carrying `on_behalf` is not warned
  about, and neither is `owner_id` on a collection that declares it, which the
  server fills in and protects itself ("Who owns a record you create").

A rule carrying a `package` tag, and the starter policy's own rules, are never
warned about.

**Schema warnings.** A schema has the same kind of warning, under the same
contract (nothing is refused, no decision changes). They are returned as
`warnings` in the `PUT /schemas/{collection}` answer, and listed for every
schema file in `schemas.warnings` of `GET /permissions/status` and in the
startup log (`[dbbasic] Schema warning, ...`). Each carries `collection`,
`field` (or null), `key`, `message`, `today` and `fix`:

- a role in a field's `permissions` that no user holds and the policy does not
  name (`"edit": ["role:employe"]`), with a did-you-mean. The entry applies to
  nobody, so whoever it was meant for gets the field's default access;
- records that hold fields the schema does not declare. A schema is loose
  unless it says otherwise: a field it does not declare is stored, unchecked,
  as a new column on every row, and anyone who may write a record may add one.
  To refuse such a write, add `"additional_fields": "refuse"` to the schema
  ([validation-and-logic.md](validation-and-logic.md#validation--declared-once-enforced-on-every-write)).

Each warning, for a policy or a schema, is one function in a list
(`object_permissions._POLICY_RULE_CHECKS`, `object_schemas._SCHEMA_CHECKS`)
that is handed the whole policy or schema; a new check is one more function.

`serious` marks the mistakes that make the policy allow more than written: a
key that would narrow an allow (`row_filter`, `collection`, `object_id`,
`fields`, `denied_fields`, `valid_from`, `expires_at`) that is ignored or null,
a deny that can never apply (a principal that matches nobody, an expiry that
does not parse, a filter that matches no row), and an ignored `rules` or
`admin_roles`. The text names rules by index and package tag and keys only:
never a rule's `reason` or a user id. To fix one, edit the rule as the `fix`
says and save the policy; the save checks your edit.

A save cannot quietly make a serious mistake "written". Saving rewrites the
file as the engine reads it, so a dropped `rowfilter` would come back as an
explicit allow on every row and the report would vanish without anyone having
decided it. So while the stored file has a serious finding, a save whose policy
still holds the affected rule in that widened form (as `GET` returns it) is
refused with a `400` naming the finding: rule index, package tag, key, what it
does today and how to fix it (`problems` carries the findings, indexed as in
the stored file). Fix the rule or remove it in the same save; any other edit
waits until then. For an ignored `rulez` or `admin_role`, write the `rules` or
`admin_roles` you meant. Smaller (non-serious) findings never block a save.

A package install does not erase a serious finding either. Installing (or
retiring a package's rules) rewrites the policy file, and it used to write
every rule as the engine reads it, so a misspelt `rowfilter` came back as a
plain allow on every row and the alert went away. A stored rule with a
serious finding is now written back exactly as the file held it, mistake
included. The engine reads it the same way, so no decision changes, and the
finding stays reported until you fix the rule with your own save.

The same holds for a misspelt top-level key with a serious finding (`rulez`,
`admin_role`): an install writes the key back under the same name with the
same value. The engine goes on ignoring it, so the rules under `rulez` still
do not apply and the default admin roles still do; the finding and its alert
stay until your own save writes the `rules` or `admin_roles` you meant. An
unknown key whose finding is not serious is dropped by an install, as before.

### Not applying an allow that is wider than written

`DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS` (default: off; `1`, `true`, `yes`
or `on` turns it on) changes what the engine does with one kind of serious
finding. While it is on, **every stored allow rule with a serious finding
grants nothing**: decisions are made as if the rule were not in the policy.
That is an allow whose narrowing key (`row_filter`, `collection`, `object_id`,
`fields`, `denied_fields`, `valid_from`, `expires_at`) is misspelt and so
ignored, or is null. The own-rows allow with a misspelt `row_filter` then
shows its users none of the rows, their own included, instead of all of them:
the engine does not guess what the key was meant to say. Rules written
correctly in the same policy grant as before.

The rule is not removed. It stays in the file and in `GET /permissions/policy`,
a save still has to fix or remove it, and a package install that rewrites the
policy writes the rule back as the file held it. Fix the key as the finding's
`fix` says and save, and the rule grants what was written.

The finding says which of the two applies, in `today`, in the `/admin/status`
alert and in the `/permissions/status` warning, and a serious finding on an
allow rule carries `applied`:

- setting on: "... ; this rule is not applied", `"applied": false`;
- setting off: "... ; this rule applies more widely than written; set
  DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS to stop applying it",
  `"applied": true`.

With the setting off no decision changes. Rules a package installs carry no
findings, so they are unaffected either way. If the findings cannot be worked
out while the setting is on, the policy is treated as one that cannot be read:
requests are refused the way they are for a policy file that does not parse,
and `/admin/status` says so.

**Deny rules are never touched by this setting.** A deny with a finding (one
that can never apply, or one whose dropped key makes it apply more widely) is
applied, or not, exactly as before, on and off. Whether a deny that never
applies should also fail closed when read is still the owner's open decision
(docs/dron.md). The serious findings that are not about a rule (an ignored
`rules` or `admin_roles` key) are not changed either. The default is off in
this release and may turn on in a later one; set the variable to `false` to
keep today's behaviour whatever the default becomes.

Identity subjects can come from trusted headers, the admin token, or DBBASIC
session tokens. The session tokens are backed by a small local registry:

```text
data/identity/accounts.tsv
data/identity/users.tsv
data/identity/sessions.tsv
```

Accounts carry tenant/subscription defaults. Users carry account membership,
roles, and user-level subscriptions. A session minted for a registered user
takes that account, role, and subscription data from the user's current rows on
every request (see "When a role change, disable or delete takes effect"),
giving permission checks the same subject shape whether the request came from
Scroll, a gateway, or a future DBBASIC login object.

New DBBASIC-created accounts, users, sessions, shared links, record IDs, and
change/audit IDs should use UUIDv4 values. Imported systems can keep their old
integer or slug IDs as compatibility columns, but new routes and generated UI
should not depend on sequential IDs. This keeps SaaS-style tenant data,
temporary links, subscriptions, shared records, and future package exports from
being tied to one database sequence. The identity registry still accepts string
IDs so Django/PostgreSQL data and older Scroll prototypes can migrate without a
flag day.

Scroll and tests can preview decisions without persisting draft rules:

```http
POST /permissions/check
Authorization: Token <token>
Content-Type: application/json
```

```json
{
  "policy": {
    "access_mode": "role_based",
    "rules": [
      {
        "effect": "allow",
        "principal": "role:sales",
        "actions": ["read"],
        "collection": "contacts",
        "row_filter": {"owner_id": "$user_id"}
      }
    ]
  },
  "subject": {"user_id": "7", "roles": ["sales"]},
  "action": "read",
  "collection": "contacts"
}
```

If `policy` is omitted, `/permissions/check` uses the persisted policy file.
The optional `now` field accepts an ISO timestamp for testing temporary access
windows.

A check that names an `object_id` is answered as the real call is. For a
user object and a subject that is neither its owner nor holds an admin
role, that is the owner rule's `404` (`"allowed": false`,
`"code": "not_found"`, `"reason": "Object not found: <id>"`), which every
route that runs or reads an object by id answers before the gate is asked
(unless the owner shared the object with that subject for what is asked:
see [Sharing](#sharing); an optional `"method"` asks about one call).
Otherwise it is the same function the object routes' gate uses: the
collection comes from the id, not from the request, and a user object is
decided as [Access Modes](#access-modes) and [Sharing](#sharing) describe.
(A subject with an admin role is answered as the operator: the admin token
is such a subject. An admin-role session is the operator only under
`DBBASIC_ENABLE_SESSION_ADMIN_GATES`; the preview cannot tell the two
apart.)

## Route Enforcement

The public server can enforce the persisted policy against object routes and
collection-record routes, but it is intentionally opt-in while auth and Scroll
editing mature.

```text
DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true
```

**Requested enforcement is always enforced.** With that flag set, every
request is decided by the policy, from the first request to the last. There
are three modes, and `permissions.mode` in `/permissions/status`, `/identity`
and `/admin/status` names the one in force:

| `mode` | Flags | What requests get |
|---|---|---|
| `off` | neither | objects open per route rules, collection data admin-gated, no audit |
| `audit` | `DBBASIC_ENABLE_PERMISSION_AUDIT=true` alone | the same as `off`; every decision is logged with `enforced: false` |
| `enforced` | `DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true` | every decision applied (and audited) |

Shadow (audit) mode exists only when you ask for it. It used to be a
fallback as well: the readiness checks below ran on every request, and while
any of them failed a requested enforcement was quietly switched off, so the
request was decided, logged and **served anyway**, to anonymous callers too.
A box that started fenced went open at runtime when its last session
expired, its last user was disabled, its users file became unreadable or its
policy file was corrupted. Nothing does that any more.

**Readiness problems are reported, not acted on by opening.** Each one is
handled by what the enforced request path does about it:

| Problem | What non-admin requests get | Way back in |
|---|---|---|
| no admin token (`DBBASIC_ADMIN_TOKEN`) | the policy's decisions; nobody can use the admin APIs over HTTP | the server refuses to start without one (below) |
| identity store unreadable (`data/identity/*.tsv`) | a request carrying a session or API key: `503` `identity_store_unavailable` with `Retry-After`; a request without one: what the policy grants anonymous callers | fix the file on the box; the admin token still works for diagnosis |
| a user's account row missing or broken (their `account_id` has no row in `accounts.tsv`, there is no `accounts.tsv`, or the row does not parse), or their rows in `users.tsv` naming different accounts | that user's sessions and API keys: `403` `account_unusable`; their sign-in: `403` `account_unusable` after the right password; other users: unaffected | restore or fix the row (`GET /admin/ops?kind=auth&event=account_unusable` names the user, account and reason); or move the user out of the account; for `reason=conflicting`, remove the duplicate user row |
| policy invalid or unreadable | `503` `permission_policy_unavailable`; the parse error is shown only to the admin token | `PUT /permissions/policy` with the admin token, or the shell |
| `password` access mode (no verifier exists) | `401` unless an explicit allow rule matches | `PUT /permissions/policy` with another mode |
| no non-admin sign-in path (the last session expired, the last user was disabled, none configured) | anonymous: what the policy grants anonymous callers, the rest `401`/`403` | the admin token: create users and mint sessions; `/setup` on a waiting one-click box; turn on a sign-in path and restart |

Every request loads the policy, the admin token's included. When the load
fails, an admin-token request is decided against the built-in default policy
instead (whose admin roles let it through), so the owner still reads, runs
and repairs while the policy file is broken; everyone else gets the `503`.
What the console sees with the admin token on a broken policy:

- `GET /admin/status` and `GET /permissions/status`: `200`, with a leading
  alert "Permission policy file is invalid: <error>" (or "could not be read"),
  `permissions.policy.valid: false`, mode still `enforced`; counts that need
  the policy are `null` (`inventory.unavailable` lists them).
- `GET /permissions/policy`: `200` with `{"policy": null, "error": "...",
  "raw": "<file text, first 64 KB>", "raw_truncated": false}`; `raw` is
  omitted when the file cannot be read at all. A non-admin gets the `503`
  with no detail. Repair with `PUT /permissions/policy`.
- Routes whose answer depends on the policy's rules (collection and schema
  listings, collection detail and change history, `GET /permissions/unshipped`,
  search) answer `503` `permission_policy_unavailable` with `error_detail`, so
  a collection never quietly becomes known or unknown.
An admin-role user signed in with a session is not the admin token: which
roles are admin is named in the policy, so they wait for the repair like
everyone else, and with `DBBASIC_ENABLE_SESSION_ADMIN_GATES` their session
does not pass the admin gates either until the policy can be read. WebDAV
answers the same `503` rather than an empty folder, which a sync client
would take as every file deleted.

A single-record read (`GET /collections/{c}/records/{id}`, `GET /api/files/{id}`)
is decided at the collection level before the record is looked up, and a row
the caller may not read answers the same `404` as an id that does not exist,
so the status tells nobody which ids exist.

A person's files have two ways in, `/api/files` and the WebDAV folder
`/dav/files/`, and under enforcement both ask the same questions in the
same order: may this subject do the action on the `files` collection at all
(no record, so no owner fallback), and only then may they do it to this
file. Every WebDAV verb that reads the folder (`PROPFIND`, `PROPPATCH`,
`GET`, `HEAD`, `PUT`, `DELETE`, `MOVE`, `COPY`) needs `read` on the
collection first; then `DELETE` needs `delete`, a rename or a replacing
`PUT` `update`, a new file `create`. A folder the caller may not read is a
`403`, never an empty listing. Under a policy with no `files` rules the
owner is refused on both, as on the record routes ([Ownership](#ownership)).

At startup the server logs a `WARNING` naming each problem and the fix, and
`GET /admin/status` leads with it in `alerts` ("Permission enforcement is ON,
and ..."). After startup, at most once a minute per process, the server
re-checks: a new problem is logged as an `ERROR`, a cleared one as `INFO`,
and each change is an ops-log row (`GET /admin/ops?kind=permission_readiness`).

**The one refusal: no admin token.** Enforcement without
`DBBASIC_ADMIN_TOKEN` refuses to start (the ASGI lifespan reports startup
failed, so uvicorn exits): the token is the way in for every other problem,
and the only way to repair a broken policy over HTTP. For one release,
`DBBASIC_ALLOW_START_WITH_BLOCKED_ENFORCEMENT=true` starts it anyway,
**enforced**, with a startup line saying so; the repair for any problem is
then the shell. It used to start the server unenforced, and no longer does;
it goes away in a later release. To serve without enforcement on purpose,
set `DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=false` and
`DBBASIC_ENABLE_PERMISSION_AUDIT=true`.

**Requiring enforcement.** A hosted, multi-user box should set
`DBBASIC_REQUIRE_PERMISSION_ENFORCEMENT=true`. The server then refuses to
start unless the mode is `enforced` (`off` and `audit` both refuse), with
one line: `Refusing to start: DBBASIC_REQUIRE_PERMISSION_ENFORCEMENT=true and
permission enforcement is off; set DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true.`
It is opt-in and changes nothing unset. Like the admin-token refusal it is
checked in the ASGI lifespan, so a server run with the lifespan turned off
(`uvicorn --lifespan off`) skips it.

`DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT` no longer does anything (it
used to force enforcement despite the readiness checks, which is now what
always happens); the server says so at startup. Remove it.

A fresh box is enforced from its first request. The supported order for a
fresh box with enforcement on:

1. set `DBBASIC_ADMIN_TOKEN` (the way in while nobody else can sign in);
2. turn on a sign-in path: `DBBASIC_ENABLE_PASSWORD_LOGIN=true`, trusted
   headers, guarded session login, or an identity source;
3. save a policy before the first start, e.g.
   `object_permission_store.replace_policy(object_permission_store.starter_policy_payload(), base_dir=DATA_DIR)`
   if you want the starter grants (a one-click box does not: its policy is the
   rules its starting apps ship). Skipping it is safe: the box
   starts deny-all and you save one later with `PUT /permissions/policy` or
   by installing packages, using the admin token;
4. start, and make the first admin through `/setup` (a one-click box, which
   answers only `/health` and `/setup` until then) or with the admin token.

Without step 1 the server refuses to start. Without step 2 it starts
enforced with a warning: only the admin token and public grants get in.

Operators can see the state through:

```json
{
  "permissions": {
    "mode": "enforced",
    "enforcement_requested": true,
    "enforcement_enabled": true,
    "enforcement_blocked": false
  }
}
```

`enforcement_blocked` is always `false` now and is kept for one release for
clients that read it.

When enforcement is on, protected routes call the same decision engine
before serving or executing data:

```mermaid
flowchart LR
    A["HTTP request"] --> B["map subject"]
    B --> C["map route to action"]
    C --> D["load data/permissions/policy.json"]
    D --> E["check_permission"]
    E --> F{"allowed?"}
    F -- yes --> G["serve route"]
    F -- no --> H["return 401 / 402 / 403"]
    E --> I["append data/permissions/audit.jsonl"]
```

Route actions currently map like this:

- `GET /objects/{id}` -> `execute`
- `POST /objects/{id}` -> `execute`
- `PUT /objects/{id}` -> `update`
- `DELETE /objects/{id}` -> `delete`
- `?source=true` -> `source`
- `?state=true` -> `state`
- `?logs=true` -> `logs`
- `?versions=true` or `?version=N` -> `versions`
- `?metadata=true` -> `read`
- `GET /collections/{collection}/records` -> `read`
- `POST /collections/{collection}/records` -> `create`
- `GET /collections/{collection}/records/{record_id}` -> `read`
- `PUT /collections/{collection}/records/{record_id}` -> `update`
- `DELETE /collections/{collection}/records/{record_id}` -> `delete`

Collection record lists apply row filters before pagination. Record detail
checks include the selected record, so owner, account, subscription, temporary
access, row-filter, and field-redaction rules can all be enforced by the server.
Record writes check the affected record. Updates also check the candidate row
after applying the submitted changes, so a user cannot pass a row filter on the
old row and then move the row into another owner/account by changing fields.
Both checks read the row before the write lock, so the write carries that
row's fingerprint and is refused with `409` `"code": "conflict"` (nothing
written) when the row under the lock is another one: a row given to someone
else between the check and the write is not written on the old decision.
The client reads it again and retries, and the retry is decided on the row
as it now is (docs/dron-write-semantics.md S52).

By default the collection record routes are admin-token gated. Read routes can
use audit or enforcement mode with the active policy. Write routes require the
admin token unless permission enforcement is enabled and the active policy
allows the matching `create`, `update`, or `delete` action. Audit-only mode logs
write decisions, but it does not authorize mutations by itself.

### Row-filter index

With enforcement on, a list of a collection (and `/api/search`, an
anonymous visitor's public rows, and the relation-label fetches a form
makes) runs the decision engine once per row of the WHOLE collection, for a
user who may see a handful. Measured in a full install: 10,044 engine calls
and about 94% of the request to list 40 visible notes out of 10,000.

```text
DBBASIC_ROW_FILTER_INDEX=off | shadow | on      (default: off)
```

- `off` -- every row is read and checked. Today's behaviour.
- `on` -- the server first plans, from the policy and the subject alone,
  the equality lookups that are a superset of the rows the subject could be
  allowed ("`owner_id` is u7", "`project_id` is one of p1, p2",
  "`is_public` is true"), finds those rows through a per-field index kept
  beside the records cache, and runs the engine on them only. The engine
  still decides every row that is returned, so the index can never show a
  row it should not; the differential tests
  (`tests/test_row_filter_pushdown.py`, `..._http.py`) are what stop it
  from hiding one. Responses are identical to `off`: same rows, order,
  `total`, `count`, `has_more`, `revs`, redaction.
- `shadow` -- both are computed, the full scan is served, and any
  difference is recorded as a `row_filter_shadow` row in the ops log
  (`GET /admin/ops?kind=row_filter_shadow`): ids and counts, never record
  contents. At most one row per collection per minute and 200 in the life
  of a process, so a wrong index cannot crowd login failures out of the
  log the lockout reads. Run this before `on`; it costs more than `off`.

A list is not narrowed, and costs what it does today, when: the subject is
an admin; the access mode allows reads without rules (`public`,
`registered`, `subscription`); a rule that applies has no row filter (the
subject sees everything) or only `ne` / range conditions; any filter in the
policy uses an unknown operator; the collection is too large for the
records cache (`DBBASIC_RECORDS_CACHE_MAX_ROWS`); or the only equality a
rule has is on a `store: extra` field. Deny rules never narrow.

The index is built lazily, one field at a time, by the first narrowed read
after each write to a collection, and only for the fields that rules and
the owner keys (`owner_id`, `user_id`, `created_by`) compare by equality.
It costs 4 bytes per row per field plus about 120 bytes per distinct value
of that field, and 0.3-0.9 ms per field per 10,000 rows to build. Measured
on 10,000 notes with the five fields the notes rules use: 3 ms to build,
0.4 MiB (40 bytes per row in all); 30,000 notes: 9 ms, 1.2 MiB. The worst
case is a field whose every value is different, about 120 bytes per row
(60 MB for one such field at the cache's 500,000-row ceiling); `id`, the
usual such field, reuses the cache's existing id index and costs nothing.
The index lives and dies with the records cache entry it describes, so it
has no invalidation of its own, no file, and no knob beyond the cache's
(`DBBASIC_RECORDS_CACHE_MAX_ENTRIES`, `DBBASIC_RECORDS_CACHE_MAX_ROWS`).

Time-windowed rules (`valid_from` / `expires_at`) are evaluated at one
instant per list request, in every mode: the collection check, the row
filter, a field filter and the field redaction all decide at the same
reading of the clock. (Before 2026-12, `off` read the clock once per check,
so a list running across the instant a rule's window closed could let a row
through under the rule and then redact it under no rule, which removed
nothing.)

Audit-only mode logs decisions without blocking the request:

```text
DBBASIC_ENABLE_PERMISSION_AUDIT=true
```

It serves exactly what `off` serves: collection records, record detail,
search and user files still need the admin token, as they do with no
permission flag at all; objects answer per their route rules. (Until this
release, turning the audit log on skipped those admin gates and served every
row to anyone, so the observer changed what was served.) That is useful
before turning enforcement on for a live app. Enforcement also writes audit
entries.

The audit log is bounded like object logs. When `data/permissions/audit.jsonl`
reaches `DBBASIC_PERMISSION_AUDIT_MAX_BYTES` (default `10485760`; `0` or less
never rotates) it is cut into `audit-<sequence>-<timestamp>.jsonl` beside it.
Each segment is gzip-compressed at the following cut, and only the newest
`DBBASIC_PERMISSION_AUDIT_KEEP_ROTATED` segments are kept (default `32`; `0` or
less keeps all). The audit endpoint reads back through the segments when the
active file holds fewer matching entries than `limit`.

Operators and Scroll can read recent audit entries through the admin-gated audit
endpoint:

```http
GET /permissions/audit?limit=100&object_id=site_home
Authorization: Token <token>
```

Supported filters are `action`, `object_id`, `collection`, `allowed`, and
`enforced`.

By default, route checks only trust the admin token and anonymous public traffic.
If a reverse proxy or auth gateway has already authenticated the request, trusted
identity headers can be enabled explicitly:

```text
DBBASIC_PERMISSION_TRUST_HEADERS=true
```

Supported headers:

- `X-DBBASIC-User-Id`
- `X-DBBASIC-Account-Id`
- `X-DBBASIC-Roles`
- `X-DBBASIC-Subscriptions`

Only enable trusted headers behind infrastructure that strips or overwrites
client-supplied copies.

### Identity sources

An *identity source* is another service vouching for who a caller is
(`object_identity_sources.py`). It takes the request headers and returns a
principal -- user id, optional account id, roles, display name -- or nothing.
Sources are configured from the environment, consulted in order (first answer
wins), and **fail closed**: an exception, a timeout, a non-200, an oversized,
redirected or non-JSON answer all mean "not authenticated by this source".

Order of resolution for a request (`_permission_identity`):

1. the admin token -- always wins, and is never forwarded anywhere;
2. a `dbk_` API key;
   a `ddt_` device token ([device-tokens.md](device-tokens.md)) is routed by
   its prefix the same way, to the device-token store and nowhere else: as a
   Bearer token or an HTTP Basic password. A good one is exactly anonymous
   rights plus `_identity.device.name`; an unknown, revoked or malformed one
   is 401 before any object runs (never anonymous), and it is never looked up
   as a session or forwarded to an identity source;
3. a local session (Authorization header or cookie);
4. configured identity sources, for an Authorization token none of the
   above recognised (cookies are never forwarded);
5. trusted headers, when `DBBASIC_PERMISSION_TRUST_HEADERS=true`;
6. anonymous.

A principal becomes the same `PermissionSubject` a session user gets (user
id, account id, roles, then project grants and record shares), so the
permission engine, owner fallback, audit log and the `_identity` an object
sees treat it exactly like a local user; `GET /identity` reports
`auth.method` as `identity_source:<name>`.

**A remote identity may not take over a local user.** When the upstream's
`user_id` names a user in this box's registry (`users.tsv`; users are keyed
by user id here, and the verify answer carries no email), the identity is
refused unless that local user is explicitly linked to the source -- the
user's `identity_source` field equals the source name (`http_verify`).
Unlinked is the default for every user. Link one with
`identity_source` in `POST /identity/users`, or from the shell:

```text
python -m object_identity_cli set-identity-source --user-id 7 --source http_verify
python -m object_identity_cli set-identity-source --user-id 7 --unlink
```

Only a row in `users.tsv` makes a user id local. A password, sessions or API
keys left under an id with no row (a user removed by hand) do not, and a
remote identity with that id cannot reach them: keys and passwords are
managed only with that user's own local session or the admin gate, password
sign-in needs a user row, and a session or key works only for whoever holds
its token. Creating a local user under such an id refuses or clears them
first (`POST /identity/users`, `clear-leftovers`).

A refusal is an `auth` ops-log row, `event: identity_source_collision`, with
the user id and `auth_method: identity_source:<name>` (never the token or its
hash), at most one a minute per source and user id. A linked user id the
local registry has disabled is refused too, as for trusted headers.

**A source confers only the roles you allow.**
`DBBASIC_IDENTITY_VERIFY_ALLOWED_ROLES` (comma-separated, e.g.
`viewer,editor`) lists the role names the verify source may confer. **Unset
or empty, it confers none**: the upstream says who somebody is, and only an
operator decides which of its role names mean anything here. Roles the
upstream names outside the list are dropped, and the drop is an `auth`
ops-log row (`event: identity_source_roles_dropped`, `label:
roles=<names>`, the user id; at most one a minute per source and user id).
A malformed name in the setting refuses the source (an `ERROR` at startup).

**A source can never make anyone admin.** `admin`, `superuser` and every
role in the policy's `admin_roles` are stripped from what a source says even
when the allowlist names them (all roles are dropped if the policy cannot be
read), upstream flags such as `is_staff`/`is_superuser` are not read, and
the operator gates (admin token, admin session) never consult sources. Note
that a policy's own `user_roles` entry for that user id still applies --
that is the operator granting it, not the upstream.

The user id must be a canonical positive integer -- a JSON int, or a string
of digits with no sign, whitespace or leading zero -- because it is the
`u_<id>_` object namespace (see
[User objects](http-api-contract.md#user-objects-non-admin-callers)). `"007"`,
`" 7"`, `7.0` and `true` have authenticated nobody. An `account_id`, when the
answer carries one, must match the account id rules (letters, digits and
`_ . : @ -`, starting with a letter or digit, at most 128 characters), so
`"../x"` is refused. The answer must also declare `Content-Type:
application/json` (a `; charset=` suffix is fine); an HTML error page with a
JSON-looking body is not an answer.

The first source is `http_verify`:

```text
DBBASIC_IDENTITY_VERIFY_URL=https://app-internal:8443/api/auth/verify/
DBBASIC_IDENTITY_VERIFY_SECRET=<shared secret, 16-512 visible ASCII characters>
DBBASIC_IDENTITY_AUDIENCE=box-a.example.com
```

Off when unset. The source is **refused** -- not used at all, an `ERROR`
line at startup says why (never quoting the secret), `GET /admin/status`
lists the same reason in `alerts` and in
`capabilities.identity.identity_source_refused`, `GET /permissions/status`
in `permissions.identity_source_refused` and `warnings` (none of them quote
the secret or the URL), and its users arrive as anonymous -- when:

- the URL is not `https://`, unless its host is loopback (`127.0.0.0/8`,
  `::1` or the name `localhost`; a Compose service name or a private
  address is not loopback). A URL with `user:password@` is refused too.
  The same check runs again before every call, and redirects are never
  followed, so a credential never crosses plain http to another host;
- the host is not loopback and `DBBASIC_IDENTITY_VERIFY_SECRET` is unset
  (or is not 16 to 512 visible ASCII characters with no spaces);
- `DBBASIC_IDENTITY_AUDIENCE` is unset or not a name (letters, digits and
  `_ . : @ / -`, starting with a letter or digit, at most 256 characters).

A configured source also counts as a user sign-in path in the
enforcement readiness check (`/permissions/status` shows
`permissions.identity_source_configured`). For a request carrying `Authorization: Token ...` (or
`Bearer ...`) it sends that header verbatim in a `GET` with
`Accept: application/json` to the URL (a 3 s deadline for the whole exchange -- connect, TLS, headers and body -- 64 KiB response
cap, no redirects followed, no proxy), and maps an HTTP 200 JSON body naming
this server as its audience to a principal.

**Wire shape, for whoever implements the verify endpoint.** The request:

```http
GET /api/auth/verify/
Authorization: Token <the caller's token, verbatim>
Accept: application/json
X-DBBASIC-Audience: box-a.example.com
X-DBBASIC-Verify-Secret: <DBBASIC_IDENTITY_VERIFY_SECRET>
```

`X-DBBASIC-Verify-Secret` is omitted when no secret is configured (loopback
only). The endpoint should compare it in constant time and refuse a request
without it, and should check that the token may be used at the box named in
`X-DBBASIC-Audience`. A token it recognises is answered `200` with
`Content-Type: application/json`:

```json
{"audience": "box-a.example.com", "user_id": 7, "username": "alice",
 "account_id": "acct_1", "roles": ["editor"]}
```

`audience` is required and must be a string equal to this server's
`DBBASIC_IDENTITY_AUDIENCE` -- a missing, different or list-valued audience
authenticates nobody (cached as a refusal for 10 s). `user_id` is required;
`username`, `account_id` and `roles` are optional.

The two refusals mean different things, so send the right one:

- `401`: **the token is not valid** (unknown, expired, revoked, not usable
  at this audience). The request itself was acceptable: the shared secret
  matched and the audience is one the endpoint serves. One user's sign-in
  fails; nothing is recorded.
- `403`: **this server is not accepted**, whatever the token: a missing or
  wrong `X-DBBASIC-Verify-Secret`, or an `X-DBBASIC-Audience` the endpoint
  does not serve. Every sign-in fails, so the server records it for the
  operator (below).

For the caller both are the same: the token is refused and the request goes
on as anonymous. Anything else (another status, a redirect, a
timeout, a body over 64 KiB) means "could not check" and the caller gets
`503`. Answers are cached, keyed by a SHA-256 of the header
value -- raw tokens are never stored or logged -- in a cache bounded to 4,096
entries: positive answers for `DBBASIC_IDENTITY_CACHE_TTL_SECONDS` (default
30; a larger value than 60 is clamped to 60 with a `WARNING` at startup, and
nothing in the upstream's answer extends it), a definite refusal (401, 403, or a 200 that is not a valid
principal) for 10 s. The lookup runs in a thread before routing so a slow
upstream never blocks the event loop.

An upstream that answers `403` (it refuses this server), or answers `200`
without this server's audience, or with something that is not a JSON object,
refuses every user it vouches for, which from outside looks like "everyone is logged out".
The sign of it: an `auth` ops-log row, `event:
identity_source_audience_refused` (one event for every "the upstream is not
accepting this server" reason), `auth_method: identity_source:<name>` and
`label: reason=upstream_forbidden refused=<n>` (the upstream answered `403`:
check **both** that `DBBASIC_IDENTITY_VERIFY_SECRET` here and the upstream's secret
match, and that `DBBASIC_IDENTITY_AUDIENCE` matches the upstream's audience
setting. A wrong secret and a wrong audience look exactly the same, by
design: the upstream answers `403` for both so that a probe cannot tell
which one it got right, and the alert cannot tell you either. Change one
setting at a time) or `reason=upstream_unavailable` (the upstream could not
be reached, timed out, or answered `5xx`, `429`, a redirect or `404`; users
get `503`) or `reason=audience_missing` (the answer has no `audience`
key -- an upstream not yet updated to echo it) or `reason=audience_mismatch`
(the key is there but is not this server's name) or `reason=not_json` (the
`200` is not a JSON object: an HTML page such as a login page the upstream
redirected to, a list, text that does not parse), at most one row a minute
per source and reason, `<n>` counting the answers refused since the previous
row. `GET /admin/status` lists an alert saying the same in plain words for
ten minutes after the last such answer, naming every reason seen; it clears
at once when the upstream answers `200` with the right audience. The newest
problem wins between an outage and a refusal: an `upstream_unavailable`
replaces an older `403` alert (so a stale "refusing" text never hides an
outage), and a later `403` or bad `200` replaces the outage.
What the operator sees is delayed by the caches: a signed-in user keeps
working for up to `DBBASIC_IDENTITY_CACHE_TTL_SECONDS` (30 s) after the
upstream breaks, and a refusal is remembered for 10 s after it is fixed, so
the alert appears when a token that is not cached reaches the upstream and a
user may stay anonymous for up to 10 s after the repair (the alert clears on
the first `200`).
`capabilities.identity.identity_source_refused` is for a source refused at
**startup** only (a bad URL, secret or audience); it stays `null` while the
upstream refuses at runtime, so read `alerts` and the ops row for those. Neither
quotes a token, a user, the URL, the secret or the audience value. A `401`
leaves no row and no alert, even when every answer is one: on a quiet box
that is just users with stale tokens.

**A credential the server could not check is a 503, not "anonymous".** When
all 8 verify slots are busy (each is held for at most the 3 s deadline, so a
slow upstream cannot keep them), or the verify service is unreachable, times out
or answers 5xx (or anything other than 200/401/403), a request that carried an
`Authorization` token meant for the sources is answered `503` with
`Retry-After: 2`. Such failures are never cached, so users are recognised
again the moment the service is back. Requests with no Authorization header,
the admin token, `dbk_` keys and local sessions never touch the verify path.

**Revocation.** A revoked token keeps working until its cache entry expires
(at most the TTL). To cut that short, the upstream calls, with the admin token:

```http
POST /admin/identity/sources/forget
Authorization: Token <admin-token>
Content-Type: application/json

{"token_hash": "<sha256 hex of the Authorization header value>"}
```

or `{"all": true}`. The hash is `sha256("Token abc123")` over the full header
value, lower-case hex -- the server never accepts, logs or echoes a raw token
here. The answer is `{"status": "ok", "forgotten": <n>}`. A lookup that was in
flight when the entry was forgotten does not store its answer.

**One Authorization header only.** A request with more than one
`Authorization` header is refused with `400` on every route, so a proxy and
this server cannot pick different credentials.

**Point it only at a trusted internal service you control.** Every caller's
credential is sent to it, and whatever it answers for this audience is
believed. Only `https` URLs (or `http` to loopback) are accepted; anything
else configures no source.

The verify service's user ids share the id space with the local identity
registry (and so the `u_<id>_` objects, grants and shares). A box can use
both only for ids that do not collide, or for local users an operator has
linked to the source (above).

The server can also mint DBBASIC identity sessions:

```http
POST /identity/sessions
Authorization: Token <admin-token>
```

The admin route can mint arbitrary operator-controlled sessions. For a login
gateway or local trusted client, `POST /identity/session` can mint a session for
an existing active user when `DBBASIC_ENABLE_SESSION_LOGIN=true` and the caller
presents `DBBASIC_SESSION_LOGIN_TOKEN`. That token is separate from the admin
token. The route accepts only `user_id`, `label`, and `ttl_seconds`; role,
account, and subscription overrides are rejected so the subject comes from the
registered user and account.

Sessions store only a token hash under `data/identity/sessions.tsv`. Requests
can then send `Authorization: Token <session-token>` or
`Authorization: Bearer <session-token>`, and the server resolves the subject
directly from its local identity store. This is the first built-in replacement
for each app hand-rolling the same "current user, current account, current
roles, current subscription" lookup.

### When a role change, disable or delete takes effect

A credential never carries more than its user has now. Sessions and API keys
name a user; on every request the server reads that user's row in
`data/identity/users.tsv` (a stat-cached parse, re-read when the file changes,
whoever changed it) and takes the user's standing and roles from it. So,
whether the change came through the admin routes, the CLI, another process or
a hand edit of the file:

| Change | Sessions | API keys |
| --- | --- | --- |
| a role removed | gone on the next request | gone on the next request |
| a role granted | applies on the next request, no new sign-in | applies on the next request |
| user disabled (any status but `active`) | refused on the next request and ended (marked revoked) | refused on the next request and deleted |
| user's row deleted | refused on the next request and ended | refused on the next request and deleted |
| user re-enabled, or re-created with the same id | old sessions stay ended: sign in again | old keys stay deleted: mint new ones |
| password reset by emailed link | every session revoked | not touched |
| password set, changed or removed by an admin (HTTP route or CLI) | every session revoked | not touched |
| an admin changing or removing their own password with their session | every session revoked except the one making the request | not touched |
| first password (signup confirmation, first-time setup, `create-superuser`) | nothing to revoke | not touched |
| the user's account disabled (`PUT /identity/accounts/{id}/status`, `disable-account`) | refused on the next request and ended | refused on the next request, **kept** |
| the account re-enabled | old sessions stay ended: sign in again | work again, unchanged |
| the account's subscription removed (a billing lapse) | still signed in; `subscription:` rules stop matching on the next request | unaffected: keys never carry the account's subscriptions |

Password changes revoke at the moment of the change, in the one function
that writes the password (`object_credentials`), so it does not depend on
enforcement or on which route or tool did it. If the new password is saved
but the sessions cannot be ended, the change is reported as a failure (HTTP
`500 password_sessions_not_ended`, CLI exit 1), not success; setting the
password again retries. API keys are a separate credential and survive a
password change. If the account may be compromised, a new password is not
enough on its own: revoke the user's keys
(`DELETE /identity/users/{id}/api-keys/{key_id}`) or disable the user
(`PUT /identity/users/{id}/status` or `/offboard`, which end sessions and delete keys).

"Ended" for the other rows happens when the credential is next presented. The status and
offboard routes revoke everything at once anyway; a status or deletion made
outside them is refused immediately and ended at first use. A user deleted
by hand and re-created with the same id before an old session or key is
presented again would find it alive, with the new row's roles, so creating a
user looks for credentials left under its id first: a password, sessions
still signed in, API keys. By default (`POST /identity/users`, the CLI's
`create-user`) the create is refused and nothing changes, with an error
naming what was found; `python -m object_identity_cli clear-leftovers
--user-id <id>` removes them (only for an id with no user), and then the id
is free. A signup clears them itself, with a warning in the log, since its id
is new and random. First-time setup and `create-superuser` keep the password
they have just written but end leftover sessions and delete leftover keys,
since they wrote neither.

Roles granted through the policy's `user_roles` map are policy, not identity,
and always applied on the next request.

Subscriptions and account membership follow the same rules as roles. A
session's account is the user's current `account_id`, and its subscriptions
are the user's own plus their account's, read from `users.tsv` and
`data/identity/accounts.tsv` (stat-cached the same way) on every request. So
a subscription cancelled on the user or on the account stops matching
`subscription:` rules on the next request; a user moved to another account
is in the new one (`account:` rules, `$account_id` row filters) on the next
request, and a user taken out of one has no account. An account whose row is
gone contributes no subscriptions; a disabled account refuses its users
altogether (below). API keys read the user's row on every request too and
have the user's own subscriptions and account; they do not add the account's
subscriptions.

#### Disabling an account, and a billing lapse

Two different operations, for two different situations:

- **Disable the account** (`PUT /identity/accounts/{id}/status`
  `{"status": "disabled"}`, or `object_identity_cli.py disable-account
  --account-id {id}`) when nobody from that account may use the box at all:
  abuse, a compromised tenant, a contract ended. On the next request every
  session and API key of its users is refused (whatever their roles, admin
  included, as for a disabled admin user), its users cannot sign in, and
  their sessions are ended. API keys are kept but refused, so a mistaken or
  temporary disable does not break the customer's integrations for good.
  Re-enabling (`{"status": "active"}`, `enable-account`) lets them sign in
  again and makes the same keys work again; no session comes back. The admin
  token, and admins who are not in the account, are never affected, so an
  operator cannot lock themselves out this way. The route writes an
  `account_status_set` ops line. Details in
  [http-api-contract.md](http-api-contract.md) ("Account Status").
- **Remove the subscription** for non-payment. A billing lapse is not a
  disable: the customer has to be able to sign in to pay. Take the plan out
  of the account's `subscriptions` (and the user's, if it was granted there):
  on the next request `subscription:` rules stop matching, while the user
  stays signed in, can sign in fresh, keeps the account (`account:` rules,
  `$account_id` filters) and their API keys. Putting the subscription back
  applies on the next request, with no new sign-in. Use
  `PUT /identity/accounts/{id}/subscriptions` `{"subscriptions": [...]}` (the
  whole list; `[]` for none) or `object_identity_cli.py
  set-account-subscriptions --account-id {id} --subscriptions pro,team`:
  input is validated, the write is atomic, and each change leaves an
  `account_subscriptions_set` ops line with who did it and the list before
  and after ([http-api-contract.md](http-api-contract.md), "Account
  Subscriptions"). A hand edit of the `subscriptions` column of
  `data/identity/accounts.tsv` is still picked up on the next request, but
  is neither validated nor recorded. A member's subscriptions are their own
  (user row) plus the account's, so a name the user holds on their own row
  survives its removal from the account; API keys carry only the user's own.
  Plan the rules so that what a lapsed customer still
  needs (their invoices, the billing page) is granted to `registered` or
  `account:` principals, not only to `subscription:` ones.

To check this, `accounts.tsv` is consulted on every request of a user who
has an account, by session or API key (one `stat`, re-parsed only when the
file changes; users with no account do not touch it). If it cannot be read the request is
`503 identity_store_unavailable` under enforcement and carries no credential
otherwise, as for `users.tsv` (below); nothing is revoked or deleted. An
account row that does not parse refuses its users without ending anything,
so fixing the row restores them. A user whose `account_id` names an account
with no row at all (or when there is no `accounts.tsv`) is refused the same
way; this used to refuse nobody. Both are fail-closed refusals with their
own code: under enforcement every request with such a user's session or API
key is `403 account_unusable` (a fixed message; the admin token sees which
account and why in `error_detail` on admin routes), otherwise the
credential carries no authority; signing in is `403 account_unusable` in
both modes, and only after the right password, so nobody learns of it
without one (the browser form redirects to `/login?error=account`). Each
refusal writes an `account_unusable` ops `auth` line naming the user, the
account and `reason=missing` or `reason=unparsed` (at most one a minute per
user, account, reason and method). A user with several rows in `users.tsv`
that name different accounts (or where one names none) is refused the same
way, `reason=conflicting`, with every account named as the `identifier`
(`acme,globex`; `(none)` for a row naming none): those rows used to merge
into a user with no account, which skipped every account check. Duplicate
rows that agree are read as before. Nothing is ended or deleted, so
restoring the row restores everyone. Users whose row names no account (a
single-user install, users created before accounts existed: an empty
`account_id` or no such column) never read `accounts.tsv` and are not
affected by its state. An ad hoc session for a user id with no row, and an
account id asserted by a gateway or identity source, are not refused for
naming an account this box has no row for. A disable written outside the route ends each session the
first time it is presented, like a user disabled by hand.

Which roles, subscriptions and account a session has depends on how it was
minted:

- **From the user's row** (every sign-in route, and `POST /identity/sessions`
  without `roles` or `subscriptions`): the user's current roles, account and
  subscriptions.
- **With explicit `roles` or `subscriptions`** (`POST /identity/sessions` for
  a registered user): the roles and subscriptions it was minted with less any
  the user no longer has, and its account only while the user is still in it.
  A narrowed session stays narrow; nothing the user does not hold gets
  through; a role, subscription or account the user gains later needs a new
  session.
- **For a user id with no row** (an ad hoc gateway session; refused under
  `DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS=true`): the roles it was minted with,
  since there is nothing to compare them with. If a row for that id appears
  later, the row caps them. An API key for such an id authenticates as the
  id with no roles, as before.
- **Written by an older server** (a `sessions.tsv` row with no `roles_from`
  column, or an `api_keys.tsv` row with no `user_bound` column): capped by the
  user's roles, subscriptions and account while the row exists, like an
  explicit session; a deleted user's old session keeps its stored values, and an old key the user id with no roles, until they expire or
  are revoked, because such rows cannot tell "deleted" from "never
  registered". Revoke them (`PUT /identity/users/{id}/status`) or wait out
  the session TTL (at most 30 days, 24 hours by default).

If `users.tsv` cannot be read, or is missing while a credential names a
registered user, or `accounts.tsv` cannot be read when a session needs its
user's account's subscriptions, the request is not guessed at: under enforcement it is
`503 identity_store_unavailable` with `Retry-After` (see Route Enforcement),
otherwise it carries no credential. Nothing is revoked, so restoring the file
restores everyone. A row that does not parse refuses that user's credentials
without ending them, so fixing the row restores them.

Users from an identity source (above) have no local session and no stored
roles here: their roles are the upstream's latest answer (less anything
outside `DBBASIC_IDENTITY_VERIFY_ALLOWED_ROLES`), trusted for
`DBBASIC_IDENTITY_CACHE_TTL_SECONDS` (30 s by default, never more than 60), or
until `POST /admin/identity/sources/forget` drops it. That TTL is the bound on
a role the upstream removed. A local row for the same id refuses them unless it
is linked to the source (`identity_source`, above). A linked row that is disabled,
or that names a local account that is disabled, refuses them on the next
request, and so does an account id the upstream names when that account has
a local row that is disabled; local roles do not cap or add to theirs. The
trusted-header path (`X-DBBASIC-User-Id`, `X-DBBASIC-Account-Id`) refuses the
same cases.

Clients can inspect or revoke their own active session without the admin token:

```http
GET /identity/session
DELETE /identity/session
Authorization: Token <session-token>
```

Those routes require an active session token and do not treat the admin token as
a user session.

The active subject can be inspected through:

```http
GET /identity
Authorization: Token <token>
```

Admin-token-gated operator routes still require `DBBASIC_ADMIN_TOKEN` by
default. A deployment can opt in to `DBBASIC_ENABLE_SESSION_ADMIN_GATES=true`;
when enabled, an active DBBASIC session whose subject has one of the policy
admin roles can pass the same gate. This is intended for Scroll/operator clients
that should stop carrying the raw deployment token after login exists.

That endpoint returns the normalized `user_id`, `account_id`, roles,
subscriptions, auth method, and permission-mode flags the server will use for
route checks.

Operators and Scroll can inspect permission rollout readiness through:

```http
GET /permissions/status
Authorization: Token <admin-token>
```

That endpoint summarizes the active mode flags, identity counts, persisted
policy shape (with `policy.findings`: the stored policy's mistakes and
warnings), covered route groups, readiness, warnings, and what looks like a
mistake in a schema file (`schemas.warnings`). Readiness is
advisory: it says what would hurt if enforcement were on now (or, when it is
on, what is hurting), and never switches enforcement on or off. It is meant
to be read before enabling enforcement on a live app. For identity-gated
modes, one of these non-admin identity paths should exist, or only the admin
token and public grants get in:
trusted proxy headers, guarded session login for existing users, password
login (`DBBASIC_ENABLE_PASSWORD_LOGIN=true`, counted before any user exists:
the first one arrives through `/setup`, signup or the admin token), an active
DBBASIC session, or a configured identity source (a valid
`DBBASIC_IDENTITY_VERIFY_URL`; see below). The startup check counts an identity
source as a sign-in path, so a deployment whose users sign in only through one
reports no problem. A verify source that is set but refused (not `https://` or
loopback `http://`, no secret for a remote host, no audience, or empty) does not count, and the server makes no network call at startup to
check that the verifier answers.

## Access Modes

Access modes answer who gets through the front door.

- `public` - anyone can read or execute public objects.
- `password` - a shared gate authenticates before policy checks.
- `registered` - any signed-in user can read or execute.
- `subscription` - signed-in users with an active subscription can read or
  execute.
- `role_based` - rules decide by role, user, account, owner, row, field, and
  action.
- `private` - owner-only fallback unless explicit rules grant access.

An access mode never opens a user object (`u_<id>_<name>`) to anyone but
its owner. `public`, `registered` and `subscription` allow read and execute
without a rule on system and package objects only; on a user object the
mode's grant reaches user `<id>` alone, and everybody else is decided as in
`role_based`: an admin role, the owner's share list (see
[Sharing](#sharing)) or an allow rule naming the `object_id`, otherwise
`403` with `"user object is not shared with this caller"`. A caller the mode itself
refuses (anonymous under `registered`, no subscription under
`subscription`) gets the mode's `401` / `402` as before.

This mattered where the gate was asked about a user object on someone
else's behalf: a site route or an override whose `object_id` is a user
object. Earlier releases ran such a route for any caller the mode let in.
Site routes now apply the owner rule before the gate, as `/objects/{id}`
always did, so a non-owner gets `404` there in every mode, whatever rule
names the object, unless the owner shared the object with them (see
[Sharing](#sharing)); the decision above is what the owner, the operator
and the users it is shared with meet.

## Rules

Rules answer what the subject can do once they are known.

Actions should stay small and explicit:

- `create`
- `read`
- `update`
- `delete`
- `execute`
- `source`
- `state`
- `logs`
- `files`
- `versions`
- `share`
- `admin`

Principal strings are portable on purpose:

- `public`
- `registered`
- `owner`
- `role:admin`
- `role:sales`
- `user:42`
- `account:customer-acme`
- `subscription:pro`

One more principal is not a subject at all: `owner_fallback`, valid only on
a deny rule, switches the owner fallback off for the rule's actions and
resource. See [Ownership](#ownership).

Explicit denies are checked before allow rules.

A deny rule with a `row_filter` is about some rows, so it does not match the
collection-level question (a list, a search, a `/ws` subscribe, asked with
no record): the list is allowed and the deny hides exactly the rows its
filter names, per record. Before 2026-11-28 such a deny refused the whole
list with 403 for every principal except `owner`.

An allow rule for `owner` is about rows too: it matches a row whose
`owner_id`, `user_id` or `created_by` names the subject, the way a rule
filtered on `{"owner_id": "$user_id"}` does. So the collection-level
question lets a signed-in subject through on it, and each row is then
decided on its own: a list shows the subject's own rows, and a `PUT` or
`DELETE` reaches the row and is refused there when the row is somebody
else's. It defers, it never grants a row. Before 2026-12-06 it matched
nothing without a record, so the record API answered 403 to the very
owners such a rule was written for (a list of their own notes, a `PUT` to
their own note) while the same rule, asked per row, said yes. It does not
defer for `create` (a create is decided on the row as sent, so a
record-less create question stays a refusal), for an anonymous caller, or
for a question about an object (a system object `notes_x` is asked about
with collection `notes`, and an `owner` rule on `notes` must not let every
signed-in user run it). A deny or require for `owner` asked with no record
still waits for the row, as before. No shipped rule names `owner`, so a
stock box answers nothing differently.

Under `legacy` only an `owner` allow **without** a `row_filter` defers.
With the owner fallback, a filtered one would open more than it says: an
owner rule for "drafts only" let the owner through the collection-level
question, the row check found a final note outside the filter, and the
fallback then granted it, so every note of theirs became editable through
the API where the route used to answer 403 (security review of A5, MED-1).
Under `legacy` a filtered `owner` allow therefore decides exactly as it
did before 2026-12-06, and saving one warns that it only takes effect
under `"combining": "dron-1"` (or how to say it under `legacy`: a
`registered` rule filtered on the owner key, plus an `owner_fallback` deny
for the actions it narrows). Under `dron-1` every `owner` allow defers and
its filter decides each row.

### Require rules: a fence every row must be inside

`"effect": "require"` (DRON 0.3) is a restrictive rule: a row its principal
reaches must match its `row_filter`, whoever allows the row: an allow rule,
the access mode or the owner fallback. It never grants anything. It is
PostgreSQL's restrictive row-level-security policy, ANDed over the permissive
ones. Only an admin role bypasses it, as an admin role bypasses every rule.

```json
{"effect": "require", "principal": "registered", "actions": ["read", "create", "update", "delete"],
 "collection": "invoices", "row_filter": {"account_id": "$account_id"},
 "reason": "every signed-in user works inside their own account"}
```

Why it exists. A tenant fence used to be written as a deny:
`{"effect": "deny", ..., "row_filter": {"account_id": {"op": "ne", "value": "$account_id"}}}`.
A deny's filter names the rows to drop, and `ne` against a variable that
resolved to nothing does not hold for a row without the field. So a
signed-in user with no account read every invoice that had no `account_id`
(for as long as the records file had no `account_id` column, which is how
every new collection starts). A require names the rows to keep.

How it is judged:

- **Order.** After the deny rules, before the access mode. A matching deny
  still refuses first and names itself.
- **A missing field refuses.** A field the row does not hold, holds as
  `null` or holds blank (or only spaces) fails every condition, whatever the
  operator, `ne` included. Blank counts as missing because a records file has
  a column only once some row was written with it: "missing" and "blank" are
  the same fact at different times, and a fence must not change when a column
  appears. An ordered condition that cannot be judged (a date bound against
  text) also refuses.
- **A variable that resolved to nothing refuses.** A condition on a
  `$`-variable that is unset for the subject (`$account_id` for a user with
  no account), blank, or not a variable the engine knows (`$acount_id`)
  holds for no row, whatever the operator: `{"vendor": {"op": "ne",
  "value": "$account_id"}}` does not let a user without an account through.
  A set-valued variable that resolves to an empty set (`$accessible_projects`
  with no projects) is an answer, "none", and is judged as one.
- **Who and what.** It applies to the subjects its principal matches, for its
  actions, on its collection, inside its time window. An `owner` require
  fences only the rows the subject owns.
- **No record.** The collection question (a list, a search, a `/ws`
  subscribe, a write's first gate) is not about a row, so a require waits for
  the row there, as a filtered deny does, and the row question refuses.
- **Writes.** A create is judged on the row as sent (owner stamped), an update
  on the stored row and on the row as it would be after the change, a delete
  on the stored row. Then, after the collection's pre-write hook and the
  computed fields, storage asks the require rules once more of the row exactly
  as it would write it, under its lock, and refuses with 403 and nothing
  written if it fails (a hook may move a row, and a computed field may follow
  a field that changed). So a write can neither reach a row outside the fence
  nor move a row out of it, nor leave a fenced field blank.
- **Refusal.** A 403 with the rule's `reason`; a single-row GET answers 404,
  as for a missing row.

What a require may say. A save and a package install refuse a require that
has no `row_filter` (or an empty one: it would refuse nothing), names no
collection, names an `object_id` (an object has no row, so it would never
apply), carries `fields` or `denied_fields` (it grants nothing, so it has no
field list; the whole row is judged), sets `on_behalf`, or uses the
`owner_fallback` marker. Time windows are allowed, as on a deny. A package
that ships a require must declare `"dron": "0.3"` or later in its manifest,
so a server that cannot read require refuses the package by its version
rather than by the rule.

A stored require with a serious mistake (a hand edit the save would have
refused) is read strictly, always, whether or not
`DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS` is on: a broken fence must never
become no fence. A row filter the engine cannot read (missing, empty or
misspelt) is one no row meets; an `expires_at` or `valid_from` it cannot read
keeps the rule in force at all times; a principal that is not one applies it
to everybody; an action that is not one applies it to every action; an
`object_id` is ignored and the rule fences its collection. Each is reported
as a serious finding in `GET /permissions/status`, saying what the engine
does. An admin role is decided before any require, so this cannot lock an
admin out of fixing it.

A restore's policy difference counts removing a require, changing its row
filter in any way, dropping one of its actions or moving its window as a
loosening; adding one tightens.

### Require rules and reads

What a require covers, and what it does not, is listed here exactly. The
record API asks the engine about each row; code that reads storage itself
asks it through one choke point, `object_access.Access`: `fenced(collection,
rows)` and `within_requires(action, collection, row)` for what it reads, and
`row_check=access.row_check(action, collection)` on every write it makes for a
person, which storage asks of the final row under its lock (a refusal is
`object_records.RowRefusedError`, answered 403 by the server). The tests are
in `tests/test_permission_require_reads.py`,
`tests/test_permission_require_owner_folds.py` and
`tests/test_permission_require_final_row.py`, through the app where there is a
route; the items marked *(read)* were checked by reading the code.

Covered:

- the record list `GET /collections/{c}/records`, with the row-filter index
  off, on and in shadow mode (the index's plan ignores require rules, which
  keeps its candidates a superset; the engine decides every row), with a
  field filter (`?field=`, matched only on rows already allowed), paging, and
  the `total` / `has_more` counts, which are taken over the allowed rows;
- a single record `GET` (404); the answer to a write, which goes through the
  same read decision as a GET by the writer *(read)*;
- `GET /api/search` (per collection, the same per-row filter);
- realtime pushes to `/ws` subscribers (per subscriber, per row);
- create, update and delete (the write gates above);
- objects that read storage directly through `object_access` (`can`,
  `readable`, `visible`, `get`), which is what pages, actions, declared
  attention counts and notifications use;
- numbers computed over every row (a code attention provider's count, the
  fringe-benefit export): `subject_reads_every_row` is no longer true for a
  subject a require applies to, judged with the engine's own reading of the
  rule's reach (`_require_miss`), so a broken require (a principal, window or
  action the engine reads strictly) counts as applying, as it does to rows;
- `object_corrections.role_grants` and `denied_by_rule`, which ask a policy
  cut down to some of its rules, keep require rules beside the denies;
- on-behalf creation (`check_create_on_behalf`);
- WebDAV listings of a user's files, which run the same per-row check *(read)*;
- the owner-scoped folds the server computes itself: `GET /api/stock` and
  `GET /api/finance/summary` (and the MCP `get_stock_levels` /
  `get_finance_summary` and AI chat tools, which call those routes), and the
  `site_stock`, `site_trial_balance` and `site_statements` pages, through a
  `fence` the folds in `object_stock` and `object_finance` now take (stock
  locations are not fenced there: they only classify moves already fenced, and
  nothing of a location is shown);
- `/api/share` (a row the owner is fenced out of is not theirs to share: 404),
  `/prefs`, `/prefs/{key}` and `/api/flags` (the caller's own preference rows);
- every package object exempted from the access guard, whatever the reason
  (the caller's own rows, a role, the children of a record read through
  `Access`, a capability link, a guest basket or checkout, the storefront
  catalog, a system write after an access check), except `admin-only`,
  `public` and box configuration of `app_settings` / `feature_flags`: reads
  go through `fenced` / `fenced_row` / `within_requires`, writes pass
  `row_check`, and `tests/test_object_access_guard.py` fails any that does
  not (its rule 3). A guest's request is judged as the anonymous subject, so
  a require whose principal is `public` fences it;
- every create or update a package object makes after asking
  `can(action, collection, stored_row)`: it passes `row_check` too, so the row
  after the change is judged (the guard's rule 4). Where a refusal there would
  come after money or another record was written (resolving a run or a
  dispute, confirming a scan, raising a time-and-materials invoice), the
  object asks `within_requires` of the row as it will be before it writes
  anything;
- reversing a journal (`action_reverse_journal`): the source journal and
  every line it mirrors must be readable to the caller, and
  `object_finance.compose_posted_journal`, given the caller's `Access`, asks
  the reversal's header, each line and the posted header before it books
  anything, and checks each write's final row;
- **a gate sums the evidence.** A read whose rows decide something rather than
  being shown (a ceiling or limit, an "already refunded / shipped / credited"
  check, a capacity or a count of places taken, a number allocation, a
  balance) is NOT fenced: a require that hid a sibling dispute's credit
  raised the credit ceiling, one that hid a refund made a retry refund
  twice, one that hid a payment freed a paid booking's place. Such a read
  takes every row. There are two kinds of gate.

  A **shared count** answers the caller only yes or no about a resource
  everyone shares: a promotion's use cap (`action_check_promotion` and
  checkout's use of a code) and a pickup window's places (`action_pickup_slots`
  and checkout's lapsed holds). Nothing of the rows is shown, copied or
  credited to the caller, so it counts every row and never refuses: a
  refusal would let any "own rows" require close the code or the window to
  every shopper. The answer is the one a box without the rule gives, and
  carries nothing of the rows beyond what it did before require existed (a
  used-up code says how many uses its limit allows, as always). The guard
  holds it to `# access: shared count (unfenced; never refuses; none of its
  rows is returned)`: not fenced, no `refuse_if_fenced` on it in its
  function, and (best effort) no name holding its rows in what the function
  returns (rule 5b; `SHARED_COUNT_FUNCTIONS` names them). Stock
  availability is read through `object_stock` and the reservations helper,
  unfenced and never refusing, as before.

  Every other gate (a **credit or copy gate**: dispute and refund ceilings,
  the "already done" checks, what is left to ship or receive, a till
  correction's evidence, a number allocation, a balance) refuses: when a
  require hides any row that matters to the decision from the caller the
  object refuses with
  `object_access.EvidenceFencedError` (`Access.refuse_if_fenced(collection,
  rows, action)`), which the server answers 403 (`forbidden`) with nothing
  written, as `action_reverse_journal` does. Fencing is only for rows shown
  to the caller or copied into what they get; where a copy cut down by a
  fence would misstate the whole (a replacement order's lines, a document's
  lines, a kitchen ticket, a packing slip) or a count on a page would be
  wrong (pick list, receiving sheet, return form, dropship margin, ledger
  integrity), the object refuses instead. The guard holds this mechanically:
  a gate read carries `# access: gate evidence (unfenced; refuses if any row
  is fenced)`, may not be wrapped in `fenced` / `fenced_row`, and its
  function must call `refuse_if_fenced` on the same collection (rule 5);
  `GATE_FUNCTIONS` lists the gates named in review and fails if any of them,
  or a function of its file it calls, fences a read. Promotions and gift
  cards looked up by their code stay fenced (an unreadable one answers as
  missing), so a refusal never says a code exists;
- **refusals are never swallowed.** `object_access.MUST_ESCAPE`
  (`PolicyUnreadableError`, `EvidenceFencedError`, `RowRefusedError`) is
  re-raised ahead of every broad `except` around a fence, a require check or
  a row check, or by the handler after it has undone what it wrote; the
  guard (rule 8) fails a broad handler that would turn one into "not found",
  "not installed" or a silent pass. A write that only clears or settles the
  claim this same request made on the same row and field (`# access: claim
  clear (same row and field this request claimed)`) carries no row check,
  so a refusal cannot leave a claim stuck; the guard checks the file writes
  that field with a row check. A delete passes only as `# access: rollback:
  <id> was created by this request` (the id written by a judged create in
  the file) or after the function asks `refuse_if_fenced(..., "delete")`.

With permissions not enforced, the server's own folds (`/api/stock`,
`/api/finance/summary`, `/api/share`, `/prefs`, `/api/flags`) apply no
require rule, as they did before require existed, and the admin token
never is fenced. Package objects do the same: with enforcement off,
`Access.fenced`, `fenced_row`, `within_requires`, `row_check` and
`refuse_if_fenced` are no-ops that never read the policy, so an object
answers exactly as it did before require existed, whatever the policy file
holds (`can` still asks the policy, as it always has). A probe compared 19
answers of the shop, basket, checkout, pickup, promotion, timer, notary and
shipping objects with the policy readable and with it unreadable against the
release before require: all identical. A policy that cannot be read is never
read as "no rows": with enforcement on, a server fold answers the usual 503
(`permission_policy_unavailable`), and `Access.fenced`, `fenced_row`,
`within_requires`, `row_check` and `refuse_if_fenced` raise
`object_access.PolicyUnreadableError`, which the server answers with the same
503 for any object that ends in it.

Not covered, and why:

- **Rollups and materialized fields.** They fold rows outside row permissions
  (the daemon's posture) into their own target collection, so a require on the
  SOURCE collection does not fence the folded totals; the target rows are
  fenced only by rules on the target collection. This is the same as under a
  filtered allow: a rollup counts rows its reader could not list. Fence the
  target, or do not declare the rollup, where the total itself must be fenced.
- **Box configuration and the admin-only and public exemptions** read
  without a fence: settings are the box's, an admin passes every require, and
  a public read is checked against a rule letting `public` read it.
- **A delete that undoes a create of the same request** (a checkout that
  takes back an order whose hold was refused): the create was judged, and the
  rollback must not be refused. It carries `# access: rollback: <id> was
  created by this request`; the guard checks the id is the one the file's
  judged create wrote, not merely that the file creates that collection.
- **Clearing a claim this request made** (a dispute's resolution claim, a
  label purchase's claim, a till approval given back): the write restores the
  same field on the same row the request claimed under a row check, and a
  refusal there would leave the row claimed for good.
- **Undoing this request's own write** (checkout's reversal of the gift-card
  debit it just made when the payment cannot be recorded; a till
  correction's void of the credit-note header it just wrote when the rest
  cannot be): the forward write was judged, and a refusal of the undo would
  leave the card charged with no payment, or an empty credit note standing.
  It carries `# access: rollback of this request's own write: <name>`; the
  guard checks it is in an `except` handler, its row is made from `<name>`,
  and its function wrote `<name>` before the `try` (rule 6b). Any failure to
  write the gift-card reversal answers that the wallet needs a human.
- **Helper modules a package object calls without a fence**, for example
  `object_banking.reconciliation`, the unattended `compose_posted_journal`
  callers (payments, expenses, stock: they book for the box, not for a
  caller), and `object_wallet` and `object_stock` functions other than
  `stock_levels`. Each reads or writes storage for its caller's object; the
  guard test does not scan helper calls.
- **The guard's granularity.** It checks that a file fences each collection
  it reads under an exemption, not that every read in the file is fenced; a
  second, unfenced read of the same collection in that file passes it. A
  read that feeds a gate is held to the gate-evidence pattern only when it
  carries the marker or its function is in `GATE_FUNCTIONS`; an unmarked gate
  read that is fenced is not found mechanically. Every fenced read in the
  require change was classified by hand (shown or gate evidence), but a new
  one relies on review.
- **Scope-wide reports.** The trial balance, profit and loss and balance
  sheet stay fenced (a report of the rows the caller may read, not a
  decision); with a require on journals they can disagree with the books.
  The kitchen board stays fenced likewise.
- **Availability.** A credit or copy gate refuses whoever runs it when a
  require hides relevant rows from them. The shopper-facing counts (a
  promotion's cap, a window's places) are shared counts and never refuse,
  but a checkout can still be refused by the gift card, the backorder
  notices or the slot's own counter row when a rule hides those from the
  shopper.
- The change history routes (admin token only), and anything with permissions
  not enforced: like every rule, a require applies to the record API only
  when enforcement is on (objects asking `Access` always apply the policy).

### How the rules combine: `combining`

A policy may say how its rules combine: `"combining": "legacy"` or
`"combining": "dron-1"`. `legacy` is the order above, and a policy without
the key is `legacy`, so a box changes nothing on upgrade. `dron-1` combines
field lists by union and takes the highest schema field level unless one
says `hidden` (below), and has no implicit owner fallback (the section after
that). Any other value is refused at save with a 400 that names the key, and
a stored file naming one cannot be read (non-admin requests get 503) rather
than being decided as another mode. The mode is reported by `GET
/permissions/status` (`policy.combining`), in each collection's permission
summary and in the trace. A package install or upgrade keeps the key.

**Switching is confirmed against a report** (owner decision A1). A `PUT
/permissions/policy` that changes the mode, either way, writes nothing and
answers 409 with `combining_report`: for a switch to `dron-1`, what each
owner loses, per collection and action, counted on the box's own rows (a
row whose owner may read, update or delete it under `legacy` and may not
under `dron-1` with the rules being saved: exactly the grants the owner
fallback makes that no rule replaces), an `owner` rule per collection that
would give them back, and the allow rules whose field lists start bounding
writes. The save goes through when it carries that report's hash as
`confirm_combining`. The hash covers the report and the policy as it will
be saved (rules, access mode, combining, roles: everything), so a hash
shown for one policy never saves another; a hash from before the rows or
rules changed is
refused with a fresh report. Each owner is judged with the roles the policy
file gives them (roles a sign-in adds could only make the same answer under
both modes, so a loss may be over-counted, never missed, on the rows read);
a collection is read up to 2,000 rows; user objects are not counted. A
restore that changes the mode, either way, is a loosening that needs
confirming, and when it switches to `dron-1` its `combining` change carries
the same losses (`owners_lose`). The request and answer are in
[http-api-contract.md "Permissions Policy"](http-api-contract.md#permissions-policy).
Require rules apply under every mode.

#### `dron-1`: field lists and field levels (owner decisions A3, A4)

The field half of `dron-1`. (Until A5 was built the whole mode was refused
at save and unreadable on disk, and tests reached this half through a
test-only engine switch, `_COMBINING_PREVIEW`, now removed: a `dron-1`
policy decided with the fallback would have granted owners what it means to
take away.)

**Rule field lists (A3).** Under `legacy` the FIRST matching allow's
`fields` and `denied_fields` are the decision's, so which fields a person
sees depends on rule order and on which of their roles' rules is listed
first. Under `dron-1` every allow rule that grants the action asked takes
part: the same tests that pick the first (in its window, the action, the
resource, the principal, and the row filter on the row when there is one).
Call them the granting rules G. A field is let through when

- some rule in G lists it in `fields`, or some rule in G has no `fields`
  (which means every field): allow-lists combine by **union**; and
- no rule in G names it in `denied_fields`: a deny-list is a **veto**,
  even against another rule that lists the field.

The owner's decision says field lists combine by union; it does not say
whether a deny-list is a field list to be outvoted. It is read the way
that gives less access, and the way A4 reads `hidden`: a field one granting
rule withholds by name stays withheld. So `registered` reading invoices
without `internal_notes` and `role:support` reading `fields: [...,
"internal_notes"]` leaves a support agent, who is also signed in, without
`internal_notes`; to show it to support, take it out of the `registered`
rule's `denied_fields` and give that rule an allow-list instead.

The decision carries `fields` = none when any rule in G has none, else the
union of their `fields`, and `denied_fields` = the union of theirs. Its
`row_filter` and `reason` are still the first granting rule's: whether a
row is allowed never depended on rule order, and A3 is about fields.

- **Deny and require rules** carry no field lists that combine: a deny
  refuses the row, and a require grants nothing and may not have `fields`
  or `denied_fields` (the save refuses them). Neither changes the fields of
  a row it lets through.
- **The access mode and an admin role** grant with no field list (every
  field), as under `legacy`. Each is a step of its own: when one decides,
  the allow rules are not consulted. (The owner fallback, which also
  granted every field, does not grant under `dron-1`: below.)
- **Several roles**: every rule whose principal matches is in G, whichever
  role it names, so holding another role can only add fields, except by a
  deny-list.
- **Per action**: G is the rules granting the action asked. A read shows
  the read rules' union. Under `dron-1` the lists of a create or update
  decision also bound the keys a write may send: a key outside the union,
  or vetoed, is refused with `403` and `denied_fields`, beside the schema
  check, and nothing is written. `id` is not judged; `owner_id` is, when
  the client sends it (the server's own stamp, when it is left out, is
  not), so a create rule with a list that should let a caller name the
  owner lists `owner_id`. An update is decided
  on the stored row and on the row as it would be, and a key must pass
  both decisions. Under `legacy` an allow rule's lists still apply to reads
  only (below). **So switching a policy to `dron-1` changes what writes are
  refused:** a rule written under `legacy` as `"actions": ["read",
  "update"], "fields": ["status"]` let its holders update any field the
  schema let them (the list only cut down what they read); under `dron-1`
  the same rule refuses an update that sends any key but `status`. A
  restore whose policy switches to `dron-1` lists these rules (every allow
  covering create or update with `fields` or `denied_fields`) in its
  `combining` change, under `write_limiting_rules`.
- **`on_behalf`**: a create whose `owner_id` names someone else needs an
  `on_behalf` grant. Under `dron-1` that decision carries the union of the
  matching `on_behalf` grants' lists, and a key must pass it and the create
  decision both.
- **No record** (a list, a search, a filter): G holds the rules whose row
  filter is handed back, so the collection-level answer is the union over
  every row the subject might reach. That only decides which fields may be
  used in a filter; each row is then re-decided, redacted and
  filter-checked on its own decision, as today.
- **Every row, whole** (`subject_reads_every_row`, for attention counts):
  under `dron-1` it is also no when any allow rule that could grant a read
  to the subject (an `owner` rule included) has `denied_fields`, since that
  veto removes a field from some row.

**Schema field levels (A4).** Under `legacy` the levels of every principal
in a field's `permissions` that matches the subject are combined by taking
the most restrictive. Under `dron-1`: `hidden` if any of them says
`hidden`, otherwise the **highest** (`edit` over `read`). So `{"owner":
"edit", "role:auditor": "read"}` is editable by an owner who is also an
auditor. `default` is unchanged: it is the level for a subject no entry
matches, not one more matching level, since counting it for everybody
would make `{"edit": ["owner"], "default": "hidden"}` hide the field from
its owner.

A field is shown when the rule lists let it through and its schema level is
not `hidden`; a write may send it when the write decision's lists let it
through and its level is `edit` (or `read` with `set_on_create`, in a
create).

**Where it is decided.** The rule lists: `object_permissions._evaluate`
(and `check_create_on_behalf`), and `object_permissions.rule_allows_field`,
the one test of a field against a decision, used by every read redaction
(the record API, search, write answers, `object_access.Access.readable` for
notifications, feeds, history lines and folds), the list filter's field
check and the write check (`object_field_permissions.denied_write_fields`).
The levels: `object_field_permissions._resolve_access`, under every read
and write. `/ws` pushes carry no fields. Each of these asks
`object_permissions.decides_dron_1` whether to apply `dron-1`, and it raises
for a mode the server does not know, so a policy object that got past the
file check cannot be applied in one place and refused in another.

**Trace.** `fields` and `denied_fields` are the combined lists. Under
`dron-1` the trace also has `field_rules`, the ids of the rules in G in
policy order (the first is the deciding rule), and the allow step's detail
says how many rules' lists were combined; a `legacy` trace is unchanged.
Schema levels are decided outside the engine and are not in the trace.

#### `dron-1`: no implicit owner fallback (owner decision A5)

Under `legacy` the engine's last step is the owner fallback ([The fallback
applies after your rules](#the-fallback-applies-after-your-rules-not-instead-of-them)).
Under `dron-1` there is no such step: **an owner gets what a rule grants
and nothing else.** When no allow rule matches, the access mode's refusal
stands, whoever owns the row.

- **What gives it back** is a rule: an `owner` rule (`{"effect": "allow",
  "principal": "owner", "actions": ["read", "update"], "collection":
  "notes"}`), or a rule filtered on an owner key (`"row_filter":
  {"owner_id": "$user_id"}`). Both work through the record API's
  collection-level question ([Rules](#rules): an `owner` allow lets a
  signed-in caller through it and each row decides).
- **User objects.** The fallback also gave the owner of `u_<id>_...` every
  owner action on it. Under `dron-1` the `owner` principal names that owner
  too (under `legacy` it names a row's owner only, and the fallback grants
  the object), so `{"effect": "allow", "principal": "owner", "actions":
  ["execute", "source", "state", "logs", "files", "versions", "share"]}`
  with no resource gives every user those on their own objects. Those
  actions are asked only about objects. A rule naming no resource covers
  every collection too, so adding `read`, `update` or `delete` to it would
  give every owner those on their rows in every collection: the `legacy`
  fallback back, without the opt-outs. For an object's `read`, `update` or
  `delete` (its `PUT` and `DELETE` methods), name the object (`object_id`).
  A deny for `owner` reaches the object owner the same way under `dron-1`.
- **`private` access mode** is unchanged: it declares "objects are their
  owners'" out loud, so it is the operator's rule, not the implicit
  fallback.
- **`owner_fallback` denies are inert**: there is nothing to switch off. An
  owner is refused with or without one; an explicit grant beside one still
  grants. They stay valid, so a package works under both modes.
- **Admins, the access mode and require rules** decide exactly as under
  `legacy`, and so does every decision the fallback did not make: on random
  policies a `dron-1` decision is the `legacy` decision with exactly the
  fallback's grants taken away (`tests/test_dron_owner_fallback.py`).

Where the fallback reached, and so where `dron-1` refuses an owner no rule
grants (each pinned in `tests/test_dron_owner_fallback.py`, with its
`legacy` control):

- `object_access` (pages, actions, hooks): `can`, `get`, `visible`,
  `readable`;
- the record API: `GET`, list, `PUT` and `DELETE /collections/{c}/records`;
- files: `/api/files/{id}` and the WebDAV folder;
- a file attached to an AI chat turn (a `read` of the file);
- the object gate every object route asks: `execute`, `source`, `state`,
  `logs`, `files`, `versions`, `share` (and `read`, `update`, `delete`) on a
  user object;
- `POST /permissions/why`: the decision is the box's, and the trace's
  `owner_fallback` step says `dron-1: no implicit owner fallback`, adding
  "legacy would have allowed it (record owner), and no rule here grants it"
  when that is so.

Each of these asks the engine (`object_permissions._evaluate`), which is the
one place the step is skipped. The row-filter planner still proposes an
owner's rows (a superset; the engine decides each).

**Package objects too.** An object that compared a row's `owner_id` with
the caller and acted on that alone was a second ownership path the engine
never saw (security review of A5, MED-2). Each such grant now also asks
the engine (`Access.can`, or `Access.visible` for a list): owning the row
narrows the engine's answer, never replaces it. Under `legacy` the
fallback grants the owner what it did; under `dron-1` only a rule does.
The objects: app-finance `reverse_journal` (the journal's owner; the
package switches the fallback off for `fin_journals`, so under both modes
only a rule lets an owner who is not a keeper reverse one, and only the
keepers may run the action on a stock install) and `setup_accounts` (the
entity), app-invoices `regenerate_portal_link`, app-timers
`timer_actions` (start, stop, running; a running timer its owner may not
stop refuses a new start), app-sites `sites_page` (an unpublished page),
app-banking `reconcile`, app-catalog `stock`, app-intake `scan_ingest`
(an earlier scan of the same document), app-mail-sync `mail_accounts` and
app-runner `run_template` (the wallet it holds money in). Pinned in
`tests/test_package_owner_paths.py`; `tests/test_object_access_guard.py`
fails on a new owner comparison in a package object that does not ask the
engine. Not owner grants, and unchanged: system objects with no caller,
consistency checks between two rows' owners, capability links (a portal
or basket token), and the in-process writes a package reserves to one
door keyed by the caller's identity, such as an agent's heartbeat and a
shopper's cart, whose rules switch the fallback off on purpose.

**The 18 owner writes nobody had decided.** Under `legacy` these were the
collections where the fallback alone gave the owner update or delete, and
the package did not say whether that was meant
(`tests/test_owner_fallback_opt_out.py`, `FALLBACK_ONLY`). A5 decides them
for `dron-1`, each the way that gives less access unless that breaks a
stock package's working flow. None does, so every one is **refused under
`dron-1`**, and each has a test. `legacy` is unchanged: the fallback still
grants all 18 there.

| Collection | Action | Owner key | Why refused under `dron-1` |
|---|---|---|---|
| attention_sources | update | owner_id | role:manager's update rule decides; the creator is not special |
| attention_sources | delete | owner_id | the installer registers and retires sources; no rule deletes one |
| billing_plans | update | owner_id | the price book is role:admin's; the creator is not special |
| billing_plans | delete | owner_id | plans are cited by subscriptions; only role:admin deletes |
| nav_entries | update | owner_id | role:manager's update rule decides; the creator is not special |
| nav_entries | delete | owner_id | the installer registers and retires entries; no rule deletes one |
| rate_cards | update | owner_id | setting a price is role:manager's; a former manager keeps nothing |
| rate_cards | delete | owner_id | rates are cited by time logs; no rule deletes one |
| cart_items | update | owner_id | app-shop's cart action changes items in process |
| cart_items | delete | owner_id | app-shop's cart action removes items in process |
| carts | update | owner_id | app-shop's actions change a cart (with `expected_rev`) |
| carts | delete | owner_id | a cart is checked out or abandoned through app-shop |
| expenses | delete | owner_id | spending is evidence once recorded; no flow deletes one |
| scans | delete | owner_id | a scan is the receipt an expense cites; no flow deletes one |
| feed_posts | update | owner_id | the feed is append-only: a correction is a new post |
| feed_posts | delete | owner_id | the feed is append-only: a retraction is a new post |
| shell_commands | update | owner_id | a history entry records what ran; its owner may delete it, not rewrite it |
| project_access | delete | user_id | a grant is revoked by its project's owner; no flow lets a grantee leave |

app-shop writes carts and their items in its own actions, which ask only
the require fences, so a shopper's cart works under both modes. The record
API never served any of these on a stock install except a grantee deleting
their own `project_access` row (leaving a project), which no package offers
as a flow. A package that wants its owners to keep one of them ships an
`owner` rule for it, which grants under both modes.

## Asking why (owner decision A7)

`POST /permissions/why` answers the operator's question "would this person
be allowed this action on this collection (this row, these fields), and
why?". The request and response are in
[http-api-contract.md "Permissions Why"](http-api-contract.md#permissions-why);
this is the design.

**Who may ask: the operator only.** The owner's decision: a non-admin can
never ask why something was allowed or refused, for anyone, themselves
included. The answer names rules, the principals they are written for,
other people's roles and whether a row matched a filter. The gate is the one
every `/permissions/*` route uses (`_permissions_gate_error`): the admin
token, or with `DBBASIC_ENABLE_SESSION_ADMIN_GATES` a session whose subject
holds one of the policy's `admin_roles`. Nothing else gets in: not a user
session or cookie, an API key, a device token, a trusted-header identity
(even one claiming `admin`), an admin-role session while session admin gates
are off, or any other role. There is no lesser "policy reader" role. A
refusal is the gate's `401` (or `403` when no admin token is configured) and
says nothing about the policy.

**Who is asked about.** Either `user`, a user id read from this box's
identity store, or `subject`, an explicit principal set.

- `user` builds the subject a session of theirs would carry now: their roles
  from `users.tsv`, their account, their own subscriptions plus an active
  account's, and their project grants and record shares. It is read through
  the same stat-cached reads a request uses, never through a session lookup
  (which can end a disabled user's sessions, a write). `identity` says
  whether that person could act at all: a disabled user, or an account that
  is disabled, missing or conflicting, is refused before the policy is read,
  so `usable` is false and the decision is what the policy alone would say.
  A user linked to an identity source gets their roles from the source at
  sign-in; the answer uses the roles this box holds and says so.
- The `user` answer can be wider than one of the person's own credentials,
  and says so in `caveats` (the decision is not changed to match any one
  credential). A session created with an explicit `roles` or
  `subscriptions` list carries only that subset (capped by the user's
  current roles), where the answer uses all of them. A request made with an
  API key carries the user's own subscriptions but not their account's, so
  it may be refused a `subscription:` rule the answer allows.
- The answer's `subject` also lists `shared_records` (collection to record
  ids), since a `$shared_records` row filter decides on them.
- A `user` with no row is `404 user_not_found`, not an anonymous answer:
  explaining a typo as "anonymous is refused" would mislead. A person the
  box has no row for (one an identity source vouches for, one not yet
  created) is asked about with `subject`.
- `subject` is decided as given, like `POST /permissions/check`: no grants
  or shares are added; `{}` is an anonymous caller.

**What is asked.** `action` and `collection`, and optionally `id`. With an id
the row is read and the decision is made on it, as the record API decides a
single row (`collection` and `record`, no `object_id`); without one it is
the collection-level question a list asks first, whose row filter is handed
back (a require rule then says `waits_for_record`). User objects
(`u_<id>_<name>`) and object ids are not asked here; `POST /permissions/check`
with `object_id` answers those with the object gate's own function.

**The answer.**

- `decision`: `evaluate_permission`'s, the same `_evaluate` that
  `check_permission` runs, so it cannot differ from what the box decides
  (`tests/test_permission_why.py` holds that as a property over random
  policies, subjects, actions and rows, through HTTP and on the engine).
- `decided_by` and `rule`: the deciding step and, when a rule decided, its
  id, position and the rule as the policy holds it (the operator can read
  the whole policy anyway). An admin role, the access mode and the owner
  fallback decide with no rule.
- `misses`: every rule a step consulted and passed over, with the first
  test it failed (the trace's `MISS_REASONS`), in the engine's order. Rules
  about other actions or collections are counted in the trace's
  `unrelated`, not listed. Rules after the deciding one were not consulted
  and are not listed.
- `require`: whether the require step was reached (`consulted` is false
  when an admin role or a deny decided first, or the policy has no require
  rule), and each fence it looked at: `refused` (the one that decided),
  `met` (the row is inside it), `waits_for_record`, or `not_applicable`
  with the reason (another principal, outside its window).
- `fields`: for each field, what the decision's rule lists say
  (`rule_allows_field`: `allowed`, `withheld_by_name`, `not_listed`), the
  schema level for this subject (`field_access`, the level every read and
  write uses) with the entries that matched and how they were combined
  (`legacy: the most restrictive`; `dron-1: hidden wins, else the highest`;
  `default`; `unconstrained`), and the outcome: `shown`/`hidden` for a read,
  `may_send`/`refused` for a create or update (under `legacy` the rule lists
  do not bound writes; under `dron-1` they do), `refused` for every field of
  a refused row. Field values are never in the answer; nor is the row. An
  update is judged here on the stored row only, where the write path also
  judges the row as it would be stored.
- `trace`: `trace_to_dict`, including `field_rules` under `dron-1`.
- `enforcement`: `enforced`, `audit` or `off`. The answer is the same with
  enforcement off; the note then says it is what the policy would decide,
  and that requests are being served without asking it.

**What it never does.** It writes nothing (no audit entry, no ops row, no
session or token touched) and runs no hook or handler: it does not enter the
write path. `tests/test_permission_why.py` snapshots the data and objects
directories around a run of questions, with reactions switched on and a
hook declared on the collection.

**A policy it cannot read.** Like other admin reads that need the policy, an
unreadable or invalid policy file answers the operator `503
permission_policy_unavailable` with `error_detail`; there is nothing to
explain, and it is not decided against the default policy. A stored
`"combining": "dron-1"` policy is refused the same way, as everywhere.

**MCP.** The MCP catalog (`object_mcp.TOOLS`) has no permission tools, so
none was added. A tool would be routed through this endpoint with the
caller's own credentials and get the same gate.

**Transitions are not explained.** The question names an action and a
collection, never a target value, so it cannot say whether a move is allowed:
a transition guard (and its principal, below) is judged at the write, against
the stored row and the value sent. The answer's field outcome for a state
field is its field permission level only.

## Transition guards that name a principal (owner decision A6)

A schema's `transitions` map says which moves a state field may make; a
guarded entry `{"to", "when"}` says on which rows. Since A6 it may also say
who:

```json
{"name": "status", "type": "enum", "enum": ["submitted", "approved", "rejected"],
 "transitions": {"submitted": [
   {"to": "approved", "principal": "role:manager", "when": {"lvl": "low"}},
   {"to": "rejected", "principal": "registered"}]}}
```

The move is allowed only when the principal matches the caller AND every
`when` pair holds on the stored row; either may be left out. A guard without a
principal is exactly what it was. A failed guard is `403 forbidden` (`... for
this subject (allowed: ...)`); a move the map does not list is `400`, as
before.

**The principal.** Written as a rule's (`public`, `registered`, `owner`,
`role:<name>`, `user:<id>`, `account:<id>`, `subscription:<plan>`) and read
by the same parser (`object_permissions.check_principal_declaration`), so a
spelling a rule refuses is refused here, with the same message, when the
schema is saved (`PUT /admin/schemas/...`) or a package is installed or dry
run. `owner_fallback` is refused: it names nobody. It is matched by
`object_permissions.principal_matches`, the rules' own test, with the
caller's roles and the ones the policy's `user_roles` gives them.

**A guard, not a grant.** Nothing widens it:

- `owner` is whoever the STORED row's `owner_id`, `user_id` or `created_by`
  names (the row before this write, like `when`), under both combining
  modes. There is no owner fallback, and under `dron-1` it does not also mean
  the owner of a `u_<id>_...` object, as an `owner` rule does. A row with no
  owner key has no owner to match.
- An admin role is held to a guard as the admin token always was to `when`:
  it matches only a guard naming that role. The admin token is `user:admin`
  holding `role:admin`.
- An anonymous caller matches only `public` (and a `when` on `$user_id`
  never holds for it).

**Several guards on one move.** A move listed more than once where any of its
entries names a principal is refused at save and install. Whether two
entries mean "either may" or "both must" was not decided by A6; refusing
grants least and can be relaxed later without changing what any stored
schema means. One entry already says "this principal and this condition". A
move listed twice with no principal on any entry means what it always did:
the first entry that holds allows it.

**Who is asked.** Guards are a property of the caller, so only a write that
has one judges them:

| Writer | Guards (`when` and `principal`) |
|---|---|
| `PUT /collections/{c}/records/{id}` (and `/admin/collections/...`, the MCP `update_record` tool, a board drag, a generated form: all this one route), and `POST` on `/collections/{c}/records` (and `/admin/collections/...`, the MCP `create_record` tool, an upload) as the move from the field's default, for anyone but the admin token | judged for the request's subject, in every enforcement mode; the policy's `user_roles` count (with enforcement off, the box's policy, not the admin gate's stand-in) |
| A package object writing for a person through `object_records.update_collection_record(..., **access.transition_guards())` | judged for `Access`'s subject (no `_identity` is anonymous, as everywhere in `Access`) |
| A package object, hook or action that passes no subject (every stock one today) | not judged: a trusted storage writer; the map still is |
| The daemon (scheduled passes, auto-transitions), the CLI, seeds | not judged; the map still is |
| `object_import` (`--update-existing`, the only bulk update) | not judged: run by the operator from the box's shell; the map still is |
| Backup and package restore | not judged and not mapped: a restore puts files back, it makes no moves |
| Replication apply (`object_records.apply_replicated_record`) | never: a follower stores what the primary decided, and has no caller to judge |

**A create is the move from the default.** A create through the record API
by anyone but the admin token is judged: a state field sent with a value
other than its default is the move default -> value, so the map, the guard's
`when` (against the incoming row) and its `principal` all apply, and a
caller allowed to create cannot start a row in a guarded state (DRON A6
review, MED-3). A value equal to the default, or a field not sent, is no
move. `owner` matches only when the new row would be the caller's (an owner
key names them and none names anyone else). A field with no default starts
blank, on create and on update alike: the map's `""` key lists the moves out of
blank; without one, a map with no guard lets blank move anywhere, and a map with
a guard moves from the field's default (a row stored blank before the default
existed is read as sitting at it). A guarded field with no default and no `""`
key is refused when the schema is saved or installed; one already stored
refuses any non-blank start for a non-admin caller (`403`). On a create, `when`
is judged against the incoming row, which the creator writes, so a `when` on a
field the creator supplies (`assigned_to: $user_id`) is met by sending it: use
a `principal` to restrict who starts a row. A refused
unlisted move is `400`; an unmet guard is `403`. The admin token is exempt,
the same exemption an owner change has, so back-office entry may create an
order `confirmed` or a subscription `past_due`; a trusted package object
or hook that passes no subject is not judged either (known issue 13 in
[dron-write-semantics.md](dron-write-semantics.md)).

**Seeing who skips the guards.** Opting in stays the object's choice, so the
gap is reported instead: saving a schema (`PUT /admin/schemas/...`, in
`warnings`), installing a package (in its `warnings`), and the governance view
(`declarations.guard_bypass_writers`) name every package object that writes a
collection with a principal-guarded state field without passing a subject. It
is a static scan (`object_governance.guard_bypass_writers`): a call of
`update_collection_record` whose collection is that literal name and that passes neither `transition_subject=` nor a `**`
mapping. A collection named by a variable is not attributed, so the list can
miss a writer; it never names one that passes a subject.

**Owner keys.** `owner` reads `owner_id`, `user_id` and `created_by`, so a
change to any of them on update is a change of owner ("Changing who owns a
record"); until the review only `owner_id` was asked, and a caller with update
could set `created_by` to themselves and pass an `owner` guard next.

There is no bulk record route: a client changes many rows by many PUTs, each
judged. An in-process caller with no subject is trusted for guards exactly as
it is for require rules: a storage write made without a `row_check` is not
fenced either, and `Access.row_check` / `Access.transition_guards` are how an
object writing for a person opts into both.

**Version.** DRON 0.3; a package whose schema names a guard principal must
declare `"dron": "0.3"` (docs/dron.md, "Versioning").

## Pointing at a record you may not act on

A rule decides who may write a row. It says nothing about the row that row
points at, and a row that points at something usually acts on it: a refund
takes money out of its payment, a payment marks its invoice paid, a line
changes its order's total, a stock move changes a product's level. Until
2026-11-30 the shipped rules for all of those were "registered users create
rows whose `owner_id` is their own", so any signed-in user could refund any
customer's payment: the refund was theirs, the money was somebody else's.

A relation states what its writer must be allowed to do to the target:

```json
{"name": "payment_id",
 "relation": {"collection": "payments", "display_field": "reference", "requires": "update"}}
```

On a `POST` or `PUT` through the record API with enforcement on, the server
reads the target and asks the engine, for the same subject and policy,
whether it may `read` it and (for `"update"`) `update` it -- exactly the
question `PUT /collections/payments/records/{id}` would ask, owner fallback,
project grants and roles included. Admins pass, as they pass every rule.

- Checked on create for every such field with a value, and on update for each
  one whose value changes.
- A target the writer may not read gets the same 400 a missing one gets
  (`references a missing record`), so the check is no oracle for ids. One
  they may read but not update gets a 403 naming the field.
- An unreadable target collection is a 503; nothing is written.
- `update` where the child moves money, stock or state of the parent (or a
  rollup on the parent sums it); `read` where it is a reference (the contact
  an invoice is for, the project a note is filed under, a public category).
  A project member with a read grant can therefore still file a note under
  the project: the engine has no "write member" action on a project row to
  ask for.
- Trusted server-side writers (actions, webhooks, the daemon) write through
  `object_records` and never reach it. An action that writes a child of a
  record it was handed asks `object_access` about that record itself (below).

`tests/test_relation_requires_guard.py` fails when a shipped collection that a
non-admin principal may create or update has a relation with no `requires`
and no stated reason (its `EXEMPT`) for going without, and when a writable
child that a parent rolls up requires less than `update` on it.
`tests/test_relation_requires_collections.py` probes every declared pointer
over HTTP as a registered user who owns nothing involved.

## Objects That Read Storage Directly

A page or action that reads records with `object_records` gets the raw row:
the collection API's rules, row filters and owner checks do not run. Such an
object is the only gate in front of what it shows or changes, so it asks the
same engine with `object_access`:

```python
access = object_access.Access(request.get("_identity"), base_dir=base)
order = access.get("orders", order_id)        # None when missing OR refused
if order is None:
    return not_found()                        # one answer for both: no oracle
if not access.can("update", "disputes", dispute):
    return {"status": 404, ...}
rows = access.visible("wallet_entries", rows) # the rows the API would list
```

It answers what the API would for the same subject under the active policy,
with two differences, both towards refusing: a request with no `_identity`
is anonymous (an in-process caller that wants authority passes one
explicitly); and an unreadable policy refuses everybody. Project and
record-share grants are resolved by the server's own code
(`object_access.with_grants`), so a rule that matches through
`$accessible_projects` or `$shared_records` matches for a project member
or a sharee exactly as it does over the API. Field redaction is not
applied: the object renders the fields it chooses.

One difference goes the other way, and it matters for `update` and
`delete`: the record API first asks the collection-level question with no
record, and `can()` with a record does not. So where a collection has no
rule for the action, the API refuses and `can()` answers with the owner
fallback: yes, for the row's owner. A collection that must be
read-only to its owners says so with an `owner_fallback` rule
([Ownership](#ownership)); do not infer it from the absence of a grant.

### The guard test: forgetting is a CI failure

Most access bugs found in November 2026 were an object that read or changed
someone's record through `object_records` and never asked. The platform
remembers the other rules for people; this one it checks.
`tests/test_object_access_guard.py` parses (with `ast`, not grep) every
`packages/*/objects/site/*.py` and `packages/*/objects/action/*.py` and
fails on any reference to a public `object_records` reader or writer
(`read_collection_records`, `get_collection_record`, `create_`/`update_`/
`delete_collection_record`, `read_collection_records_where` and the rest of
the lists in the test) unless one of these holds:

1. **The file asks `object_access` about that collection.** An `Access`
   object's `.get(collection, id)`, `.can(action, collection, record)`,
   `.visible(collection, rows)` or `.reads_every_row(collection)` appears in
   the same file, with the same collection (a literal, a module constant, or
   the same variable expression). Asking about `orders` does not cover
   `order_lines`: each collection needs its own question or its own
   exemption. The test checks that the file asks, not that the answer is
   used; reading the diff for that is still a person's job.
2. **The call carries an exemption comment** on its own line or on a comment
   line directly above it:

   ```python
   # access: box configuration
   rows = object_records.read_collection_records("app_settings", base_dir=base)
   ```

   The reason is a sentence a reviewer can check against the code around it
   ("box configuration", "system write after the access check above",
   "capability link: the invoice is found by its secret portal_token",
   "public catalog", "the caller's own row: owner_id is the caller's
   user_id"). Two reasons are checked against the rules files: `admin-only
   object (...)` needs every `execute` grant for the object to be
   `role:admin` (none at all also counts), and `role-only object (...)`
   needs at least one grant, all of them `role:*`. `public ...` needs a
   rule letting `public` read the collection, and covers reads only.

A hand-written `owner_id == user_id` test is not an exemption for the
reason in [Objects That Read Storage Directly](#objects-that-read-storage-directly):
the ones that let a row with a blank owner through disagreed with the API
for admins, roles and unowned rows, and were the bugs. Where the filter is
strictly tighter than the engine (the caller's own rows and nothing else)
say so in the comment; where it can pass a row the engine would refuse, use
`object_access`.

Require rules made "strictly tighter" untrue for every exemption that acts
for a person: a require may fence a person out of some of their own rows, a
role out of some rows it reads, and a guest out of rows a capability link
reaches. So the guard checks two more things mechanically, whatever the
reason's wording. Every exempted create or update passes
`row_check=access.row_check(action, collection)` on the call itself, except
under `admin-only`. Every exempted read or delete applies the caller's
require rules to that collection in the same file (`access.fenced`,
`access.fenced_row`, `access.within_requires`, an `Access` ask, or
`object_corrections.denied_by_rule`, which keeps every require), except under
`admin-only`, `public`, and box configuration of `app_settings` or
`feature_flags`; a delete that undoes a create of the same collection, made
with a row check in the same file, also passes. And every create or update
decided through `Access` passes that `row_check` too, because
`can(action, collection, stored_row)` judged the row before the change
([Require rules and reads](#require-rules-and-reads)).

New public functions in `object_records` must be classified in the test
(reads rows, writes rows, or neither), so the list the guard enforces
cannot go stale. Objects under `objects/system`, `hook` and `webhook`, and
helper modules at the repository root, are not scanned.

## Package Rules And Upgrades

An installed package's rules sit in the same policy file as the operator's,
each stamped `"package": "<id>"` when the install appended it. Installing a
package again (an upgrade) does two things to that file, in this order:

1. **Retires the rules the package has withdrawn.** A live rule is removed
   only when BOTH hold: it is tagged as this package's, and it is identical
   (everything but `reason`) to a rule the package is known to have shipped
   and no longer ships. "Known" is the rules recorded at the package's last
   install (`permissions` in `data/package_baselines/<id>.json`), or the
   `retracted` list in the package's permissions file
   ([`package-authoring.md`](package-authoring.md)).
2. **Appends the rules it ships that are not in the policy.**

Until 2026-11-28 only step 2 existed, so a package that deleted a grant or
added a row filter to one (a different rule) fixed new installs only: an
existing box kept the old, wider rule, and an allow rule that is still in
the policy still allows.

What an upgrade will not do is remove something it cannot prove the package
put there:

- a rule with no `package` tag is the operator's, even when it is identical
  to one a package withdrew (reported as `operator_rule`: it is now the
  only thing keeping that grant alive);
- a rule the operator edited keeps its tag but no longer matches what was
  shipped, so it stays (reported as `unaccounted`). To keep such a rule and
  stop it being reported, delete its `package` field; to drop it, delete the
  rule;
- a rule another installed package still ships changes hands
  (`reassign`) instead of being removed.

A box installed before the baseline recorded rules has no record of what it
was given. On it, only the rules a package explicitly `retracted` are
removed; any other tagged rule the package does not ship is `unaccounted`
until its first upgrade has recorded a baseline.

Where to look:

- the dry run (`GET /packages/{id}?dry_run=true`) and the install response
  carry `permission_retractions`: one entry per rule with `action`
  (`remove`, `reassign`, `keep`), `because`, `why` and the whole `rule`;
- `GET /packages/{id}/changes` keeps every removed or reassigned rule
  whole, so a grant an upgrade took away can be read back and, if it was
  wanted, put back by hand without a package tag;
- the restore point taken before the install includes the policy file;
- at any time, the rules in the policy that no installed package ships:

```http
GET /permissions/unshipped
Authorization: Token <admin-token>
```

```json
{
  "status": "ok",
  "rules": [
    {"index": 41, "state": "retracted", "package": "app-notes",
     "rule": {"effect": "allow", "principal": "public", "actions": ["execute"],
              "object_id": "site_notes", "package": "app-notes", "...": "..."}}
  ],
  "count": 1,
  "policy_rules": 212,
  "installed_packages": ["app-notes", "app-tasks"],
  "wide_rules": [],
  "warnings": []
}
```

`state` is `operator` (no package tag), `retracted` (the package's next
install will remove it), `unaccounted` (tagged for an installed package
that neither ships nor retracts it) or `package_missing` (tagged for a
package that is not installed or whose files are not on this box). A listed
rule that is wide (see "A wide rule left over from an older starter policy")
also has a `wide` string, and `wide_rules` lists every wide rule in the whole
policy as `{index, package, why, rule}`. The report is read-only.

**Upgrading a box that predates this:** reinstall each installed package
(`POST /packages/{id}/install` with `{"allow_replace": true}`; take one
`POST /admin/backups` first and add `"restore_point": "<backup id>"` to each
install so the run does not write a full archive per package), read
`permission_retractions` in each response, then read
`GET /permissions/unshipped` once and decide about whatever is left.

## What Runs Outside The Policy

The policy decides what a *request* may do. The daemon and the scheduler are
not requests. They run as the system, with no user behind them, so the policy
is never consulted for what they do:

- The daemon (`object_daemon.py`) imports no permission code. Its passes
  (scheduler, queue, rollups, auto-transitions, notifications, mail sync,
  scheduled backups and the rest) read and write through `object_records`
  with a fixed system actor such as `daemon:scheduler`, which never asks
  `object_permissions` for a decision.
- A scheduled object method runs through `execute_object` with an empty
  payload and no identity: it runs as itself, not as whoever scheduled it and
  not as the admin. `execute_object` makes no policy decision either; the
  policy is only applied by the HTTP routes in front of it.

Why: there is nobody to ask. A nightly backup or a queue drain has no session,
and a rule written for "registered users" or "owners" has no meaning for it.
Making these jobs depend on the policy would also let a broken or restrictive
policy stop backups and queues.

What an admin should take from this:

- A deny-all policy does not stop scheduled work. Rules cannot be used to
  switch off a scheduled job; remove the task instead (the scheduler task
  endpoints under `/daemon/scheduler/tasks` need the admin token).
- Whoever can install an object that schedules itself, or create a scheduler
  task, is in effect granting that code system-level access to records. Treat
  that as an admin decision.
- User-namespace objects (`u_<uid>_*`) are the exception to "unrestricted":
  when scheduled they still run in the sandboxed worker described at the top
  of this page, so they reach only their own state, logs and files. The
  sandbox is the boundary there, not the policy.
- Decisions made by these jobs are not in the permission audit log, because no
  decision is made. Look at the daemon log, `scheduler_runs` and the activity
  log instead.

## Ownership

The old object convention still matters:

```text
u_42_report
```

That object belongs to user `42`. Owners can read, execute, update, inspect,
share, and delete their own user objects unless a policy blocks it: an
`owner_fallback` deny naming the object, or `"combining": "dron-1"`, under
which only a rule grants it ([no implicit owner fallback](#dron-1-no-implicit-owner-fallback-owner-decision-a5)).

Records can also carry ownership fields:

```json
{
  "owner_id": "42",
  "customer_account_id": "customer-acme"
}
```

The server can use `owner_id`, `user_id`, or `created_by` as owner fields for the
basic fallback. Application objects can add richer policy around account,
department, project, team, or customer ownership.

### The fallback applies after your rules, not instead of them

The owner fallback is the last step of the decision: when no allow rule
matches, whoever one of those three fields names may still `read`, `update`
and `delete` the record (and `execute`, `source`, `state`, `logs`, `files`,
`versions`, `share`). **Leaving an action out of a collection's rules
therefore does not refuse it to the row's owner.** A collection whose only
rule is "the owner may read their own rows" is, as far as the engine is
concerned, also updatable and deletable by that owner. This is `legacy`
only: under `"combining": "dron-1"` there is no fallback, and the owner
gets what a rule grants ([no implicit owner fallback](#dron-1-no-implicit-owner-fallback-owner-decision-a5)).

Where that answer reaches:

- `object_access` (pages, actions, hooks): always. `Access.can("update",
  collection, record)` is true for the owner.
- The record API (`PUT` / `DELETE /collections/{c}/records/{id}`): only when
  the subject first passes the collection-level question the API asks
  before it looks the record up, which has no record and so no fallback.
  With no update or delete rule on the collection that question is a 403,
  which is why a stock install refuses the owner. It stops refusing as
  soon as ANY allow rule for that action matches the subject at the
  collection level, row filter or not (an unfiltered `owner` rule
  included, see [Rules](#rules)): a rule "support may update runs
  that need review" lets a support user update their own settled runs,
  through the fallback. Do not rely on the first question as access
  control; it exists so a missing id cannot be told from a forbidden one.
- Files (`/api/files/{id}`, the WebDAV folder, and a file attached to an
  AI chat turn, `POST /api/ai/chat` with `attachments`): the same as the
  record API. With no `files` rule for the action, the owner is refused
  there too. An attachment is a `read`; a refused one fails the turn with
  a 400 before anything is sent to the provider, and a file refused on
  its record reads like a missing one. Attachments are owner-only on top
  of that, whatever the policy says. In audit mode the attachment is sent
  as before, and both questions are recorded in the permission audit log
  (`enforced: false`), a would-be refusal included.
- "Owner" is whoever those fields name. A grant row that names its grantee
  in `user_id` makes the grantee its owner.

### Switching the fallback off for a collection

A package (or an operator) that means "only what the rules say" ships a
rule that says so:

```json
{
  "effect": "deny",
  "principal": "owner_fallback",
  "actions": ["update", "delete"],
  "collection": "template_runs",
  "reason": "a run is read-only to the person it belongs to"
}
```

It is consulted in one place: after the allow rules have found nothing, and
only when the fallback would otherwise have allowed. So:

- an explicit allow rule for the same action still grants. This is the
  difference from an ordinary `deny`, which is checked first and beats
  every allow. "Owners may edit their own drafts" beside an opt-out for
  `update` lets drafts be edited and nothing else;
- admins are decided before any rule, and in-process writers
  (`object_records`, the daemon, an action's own writes) never ask;
- the refusal is a 403 carrying the rule's `reason`;
- `actions` may be `["*"]`; a rule naming neither a collection nor an
  object switches the fallback off for the whole policy; a `row_filter`
  limits it to the rows it names; `valid_from` / `expires_at` work as on
  any rule;
- naming an `object_id` covers the `u_<id>_...` convention above, except in
  `private` access mode, where object ownership is the access mode itself.

`owner_fallback` on an allow rule does not parse: it would grant nothing
while reading as if it did.

The packages that ship one, and the collections whose packages are silent
about whether the owner may update or delete, are both listed in
`tests/test_owner_fallback_opt_out.py` (`OPTED_OUT`, `FALLBACK_ONLY`), which
fails when a new collection or a narrowed grant leaves an owner's update
or delete resting on the fallback alone. The 18 in `FALLBACK_ONLY` are
decided for `dron-1` (all refused, the table under
[no implicit owner fallback](#dron-1-no-implicit-owner-fallback-owner-decision-a5));
under `legacy` the fallback still grants them.

### Who owns a record you create

On `POST /collections/<name>/records`, for a collection whose schema declares
an `owner_id` field and a caller signed in as a person (a session or one of
their API keys):

| `owner_id` sent | What happens |
|---|---|
| left out, or blank | The caller owns the row: the server fills in their id **before** the permission check, so a rule filtered on `{"owner_id": "$user_id"}` judges the row they will actually own. The returned record shows it. |
| the caller's own id | Kept. |
| somebody else's id | Kept exactly as sent, and refused with `403 {"code": "forbidden", "field": "owner_id"}` unless the caller holds an admin role or an allow rule with `"on_behalf": true` covers this create. Nothing is written. |

The server never rewrites an `owner_id` the client sent. It used to: a
treasurer recording a donation for a donor got `201` and a row the server had
quietly made the treasurer's own, so the donor never saw it.

`on_behalf` is the grant for staff entering records for members, donors or
patients:

```json
{"effect": "allow", "principal": "role:treasurer", "actions": ["create", "read"],
 "collection": "donations", "on_behalf": true,
 "reason": "the treasurer enters donations for donors"}
```

It is deliberately narrow, and a rule outside this shape makes the policy
invalid rather than granting nothing: an allow, naming a collection, covering
`create`, for a `role:<name>` or `user:<id>` principal. `registered`, `public`,
`owner`, `account:` and `subscription:` are refused, because a row owned by
someone else is theirs to read, change and delete (the owner fallback above),
and "any signed-in user may plant rows in anyone's account" is the forgery
this check exists to stop. The rule's `row_filter` still has to match the
record as sent (an on-behalf grant limited to `{"fund": "general"}` does not
cover other funds), and an explicit deny still wins. A create grant without
`on_behalf` -- even one with no row filter -- lets its principal create rows
they own, and only those.

The admin token is not a person: seeding, migration and scripts that send an
`owner_id` keep it. Only `owner_id` is handled this way; `user_id` and
`created_by` are written as sent and judged by the rules like any other field.
`tests/test_create_owner_id.py` walks each case through HTTP.

### Who owns a machine-raised invoice

An invoice the platform raises for a customer is the CUSTOMER's row: checkout
files a signed-in buyer's sale under the buyer, the subscription biller under
the subscriber, and since app-invoices 0.25.0 `action_generate_tm_invoice`
gives a time-and-materials invoice and its lines to the customer it bills
(the owner's decision B3a, 2026-12-06). That is how the customer sees their
invoice: the registered own-row grant (`owner_id: $user_id`), with the
money and lifecycle fields staff-only by field permission.

- **Who the customer is.** The contact `customer_id` names. It is asked the
  record API's `relation.requires read` question first, so a manager names
  only a contact they may read, and a missing one and a hidden one get the
  same 400. The customer's account is the user the contact is LINKED to by
  `contacts.linked_user_id` (app-contacts 0.4.0, app-invoices 0.26.0), while that
  user exists and is active. No link, or a link to a user who is missing,
  disabled or pending, means no account: the invoice is then owned by
  nobody, staff reach it by role, the customer by its pay link, and the
  answer carries `owner_note`.
- **The link, never an email.** `contacts.linked_user_id` is staff-edit by field
  permission (`role:manager`, `role:owner`, admin) and read only to
  everyone else, the contact's owner included, on create and on update. A
  contact's email is unverified text its owner may edit, so it is never
  matched to a sign-in: 0.25.0 did match it, and a plain project member who
  filed the client's contact and typed their own address on it became the
  owner of the client's invoice (the B3 security review). The field
  permission decides who may write the field; the contact rules still
  decide who may update the row, so a manager links a contact they may
  update (their own) and an admin links any. It is deliberately not
  called `user_id`: that is an owner key, so the owner fallback would have
  made the contact the linked customer's own row to read, edit and delete.
- **Who raised it.** `raised_by` (read only) records the manager whose
  run it was. They may regenerate its pay link while they still hold a role
  that may update invoices (asked of the role rules alone); a raiser who has
  lost the role may not. A contact linked to the caller is refused (403,
  field `customer_id`): an invoice a manager raises is never their own. A
  non-admin's `owner_id` may only repeat the customer's account; an admin,
  or an in-process caller, names the owner.
- **What the owner may change.** Owning an invoice is how its customer
  reads it, not a right to rewrite it: `number`, `notes`, `customer_id`,
  `customer_name`, `customer_email`, `customer_address` and `payment_link`
  are staff-edit (`role:manager`, `role:owner`, admin; invoices v16), beside
  the money and lifecycle fields that already were. Whoever may create an
  invoice still fills them in on create (`set_on_create`); after that the
  owner gets `403` with `denied_fields`. Actions and other in-process
  writers are not held to field permissions and set them as before.
- **Invoices stored before 0.25.0** are not rewritten. They keep the owner
  they were raised with -- the raising manager (0.24.1), or before that
  whoever logged the first billed hour -- and read `raised_by` empty. An
  admin who wants such a customer to see their invoice moves it by hand
  (below); to find the ones owned by an employee, look for invoices whose
  notes start `Generated by action_generate_tm_invoice` and whose
  `raised_by` is empty. An invoice raised by 0.25.0 for a contact whose
  email matched a sign-in keeps that owner too; check those against the
  contact's link.
- **Not closed here (LOW 3 of the review).** A manager's role, and the
  owner's since B3b, may create `refunds` and `invoice_credits` rows
  directly through the record API, not only through app-counter's
  corrections. A refund still passes app-payments' refunds hook (what the
  payment can give back), but nothing asks for a reason code or a sale.
  The review rated it low and it was kept: the owner and managers are the
  people trusted with money back.

### Changing who owns a record

On `PUT /collections/<name>/records/<id>` under enforcement, an `owner_id`,
`user_id` or `created_by` that differs from the stored one is a change of
owner (each of the three names an owner to every `owner` rule, the owner
fallback and an `owner` transition guard), and it needs exactly what creating
the row with that `owner_id` needs: an admin role, or an allow rule with
`"on_behalf": true` covering `create` on the collection whose row filter
matches the record as it would be. Anything else is
`403 {"code": "forbidden", "field": "<the key>"}` and nothing is written. The
three are checked whether or not the schema declares them: a schema that
allows additional fields stores them, and the engine reads the stored value.
Until the DRON A6 review only `owner_id` was checked, so a caller with update
could set `user_id` or `created_by` to themselves and own the row from the
next request on.

- An `owner_id` sent unchanged is no change: clients that PUT back the whole
  record they read are not refused.
- Taking a row for yourself, or clearing its owner, is a change of owner too
  (the old owner loses it) and is asked the same way.
- An owner's own row-filtered grant (`owner_id: $user_id`) already refused
  giving a row away, because the rule is judged on the record as it would
  be. This closes the other door: a role with an unconditional update grant
  (a billing manager on invoices, a manager on expenses and time logs, an
  assignee on a task) could hand any row to any user.
- The admin token and in-process writers (actions, the daemon) are not
  asked; an action that moves records between owners decides that itself.

## Sharing

### Sharing a user object

A user object `u_<id>_<name>` is shared by its owner, not by a policy rule.
The owner names another user id and the methods that user may call:

```http
PUT /objects/u_42_shared_report?shares=true

{"user_id": 99, "methods": ["GET"]}
```

After that, user 99 can `GET /objects/u_42_shared_report` and receives what
the object's code answers them. Everybody else still gets `404`. The switch
`DBBASIC_ENABLE_USER_OBJECT_SHARING=true` must be on (default off). The
whole design, the reference and how to hide fields from the people an
object is shared with are in
[user-object-sharing.md](user-object-sharing.md).

What the policy does and does not do for a user object:

- A user object is in no collection's scope: an allow rule that names a
  collection never grants on it, whatever the owner called it
  (`u_42_tools_export` is not opened by a grant on `tools`), while other
  objects are checked under the collection their name starts with
  (`tools_export` under `tools`).
- An allow rule naming no resource at all (no `collection`, no `object_id`,
  such as a `registered` read+execute rule) does not open it to anyone but
  its owner; for the owner it applies as before.
- The access mode does not share it either: see
  [Access Modes](#access-modes).
- An allow rule naming its `object_id`
  (`PermissionRule.allow("user:99", ["read"], object_id="u_42_shared_report")`)
  is read by the engine and by in-process callers, and opens **no route**:
  `/objects/{id}`, site routes and site hosts answer anyone but the owner,
  the operator and the users in the owner's share list `404`, whatever
  rules exist. Saving such a rule returns a warning that says so. The
  operator shares an object the same way its owner does.
- Deny rules still apply, to the owner and to the users it is shared with:
  a deny naming the object, or the collection its name starts with, refuses
  a call the share would have let through.

With enforcement on, a call through a share is decided as an allow rule
for that one user on that one object, with the reason
`shared by the object's owner`; that is what the permission audit records.

### Sharing records

Sharing records is just a rule. Account sharing:

```python
PermissionRule.allow(
    "account:customer-acme",
    ["read"],
    collection="invoices",
    row_filter={"customer_account_id": "$account_id"},
)
```

That covers the common case where a customer has multiple employees and they all
need access to the customer portal, invoices, files, or support tickets.

Project sharing — "records I own OR records in a project shared with me" —
uses grant records plus one filter value. Grants are rows in the plain
`project_access` collection (`project_id`, `user_id`), so sharing is data:
browseable, audited, versioned. Before checks run, the server resolves the
subject's grants; rules opt in with `$accessible_projects`, which matches
when the record's field value is any granted project id:

```python
PermissionRule.allow(
    "registered",
    ["read"],
    collection="notes",
    row_filter={"project_id": "$accessible_projects"},
    reason="notes in shared projects are readable",
)
```

Pair it with an owner rule on the same collection: matching stays
first-rule-wins at the collection level, but list, single-record, and
search reads evaluate rules per record, so "own" and "shared" rules
combine naturally. The engine itself stays pure — grant resolution is IO
the server does once per request, and the subject carries the result.

Granting is self-serve through the companion value `$owned_projects`,
which resolves to the projects whose `owner_id` is the subject. "Only a
project's owner may share it" — a cross-record condition — becomes a
plain row filter on the grant collection itself:

```python
PermissionRule.allow(
    "registered",
    ["create", "read", "delete"],
    collection="project_access",
    row_filter={"project_id": "$owned_projects"},
    reason="project owners share and revoke access to their own projects",
)
```

Creating a grant is creating a record; revoking is deleting it; both are
audited and appear in the change history like every other write.

Grants carry a `permission` of `read` or `write`. Most rules only need
membership (`$accessible_projects`), but some need to tell read grants
apart from write grants — "only project writers may publish" — and that
narrower set is `$writable_projects`, resolved from the same
`project_access` rows filtered to `permission == "write"`:

```python
PermissionRule.allow(
    "registered",
    ["update"],
    collection="docs",
    row_filter={"project_id": "$writable_projects"},
    reason="only writers may edit docs in a shared project",
)
```

It resolves the same way and is available everywhere
`$accessible_projects` and `$owned_projects` are: row filters and, for
schema-declared lifecycle fields, transition guards (see the
`transitions` field key in docs/schema-forms.md).

## Row And Field Rules

Row filters model rules like:

```text
sales reps only see their own leads
```

As data:

```python
PermissionRule.allow(
    "role:sales",
    ["read"],
    collection="contacts",
    row_filter={"owner_id": "$user_id"},
)
```

A row filter never matches a field the record does not have. A collection's
file only gains a column once some record is written with it, so "the record
has no `owner_id` at all" is an ordinary state, not a corrupt one, and it is
treated exactly like the column being present and empty:

| the filter value | field missing or null | field present, empty | field has a value |
|---|---|---|---|
| `$user_id` / `$account_id`, resolved | no match | no match | match when equal |
| `$user_id` / `$account_id`, unresolved (anonymous visitor, user with no account) | no match | no match | no match |
| `$accessible_projects` and the other set-valued variables | no match | no match | match when a member |
| a literal value | no match | match only for the literal `""` | match when equal |
| a literal `null` | no match | no match | no match |

This is the same answer for an allow rule and for a deny rule: there is one
comparison, and the effect only decides what a match means. So the account
example above stays correct if it is generalised from
`account:customer-acme` to `registered` ("every customer sees their own
invoices"): a signed-in user with no account matches no invoice, including
in a collection where no invoice has a `customer_account_id` yet. Before
this was pinned (tests/test_permission_missing_column.py) an unresolved
variable compared equal to a missing field and such a rule matched every
row until the column was first written.

(The set-valued row assumes what the server guarantees: it drops grant rows
with an empty id before building those sets, so `""` is never a member.)

The table is about equality and membership. The `ne` operator is not part
of it and is unchanged: `{"op": "ne", "value": X}` is plain inequality with
a missing field read as null, so a missing field matches `ne` for any real
`X` and does not match it when `X` is unresolved or null -- while an empty
field does match `ne` against an unresolved `X`. A rule that depends on
that corner should say what it means with a second clause.

The ordered operators (`gte`, `lte`, `gt`, `lt`) compare numbers as numbers
and ISO dates and datetimes as instants in UTC: a trailing `Z` or an offset
says the zone, a value with no offset is UTC, and a date alone is UTC
midnight. So `{"created_at": {"op": "lt", "value": "2026-01-01"}}` compares
with the `created_at` the server stamps (`...Z`). Before 2026-12-03 a date
alone was read with no zone, comparing it with a stamped datetime failed,
and the failure was read as "no match": such a deny refused nothing and
such an allow granted nothing.

An ordered condition can also be impossible to judge: the record has no
such field, the bound is a `$`-variable with no value (or a set), or the
bound is a number or a date and the stored value is blank or text. That is
the one place the effect changes the answer:

| rule | cannot judge |
|---|---|
| allow (and attention counts, list filters) | no match: grants nothing |
| deny (and the `owner_fallback` opt-out) | the deny holds: refused |

A deny's other conditions still decide, since a filter's conditions are
ANDed: a deny that names a status or an owner still spares a row with
another one. A deny that should spare blank rows says so beside its bound:
`{"approved_at": [{"op": "lt", "value": "2026-01-01"}, {"op": "ne", "value": ""}]}`.
A bound that is plain text (neither a number nor a date) is compared as
text and can always be judged.

Field rules model cases like hiding salary, internal notes, cost, or private
metadata:

```python
PermissionRule.allow(
    "account:customer-acme",
    ["read"],
    collection="invoices",
    fields=["invoice_id", "status", "total"],
    denied_fields=["internal_notes"],
)
```

Schema field permissions add the generated-form version of the same idea. They
live next to field metadata so Scroll can render the right controls and the
server can enforce the same decision:

```json
{
  "name": "margin",
  "type": "currency",
  "permissions": {
    "admin": "edit",
    "sales": "hidden",
    "viewer": "hidden"
  }
}
```

The access levels are:

- `edit` - visible and writable
- `read` - visible but not writable
- `hidden` - removed from reads and not writable

Principal keys can be role names such as `sales`, or full principals such as
`role:sales`, `user:42`, `account:customer-acme`, `subscription:pro`,
`registered`, `public`, or `owner`. Grouped access lists are also accepted:

```json
{
  "name": "notes",
  "permissions": {
    "edit": ["owner", "role:admin"],
    "read": ["role:support"],
    "default": "hidden"
  }
}
```

When multiple principals match one subject, the most restrictive field access
wins. Schema field permissions only refine fields after the broader policy has
already allowed access to the row.

### Field permissions on writes: what is checked, and the known limits

**Known limits, pending the owner's rule-combining design.** This is what the
engine does today, pinned by `tests/test_field_permission_semantics.py`; do
not build on the corners below as if they were promises, and expect them to
change together with that design. Two of them are what `dron-1` changes
(decisions A3 and A4, built in the engine, not yet available on a box; see
"`dron-1`: field lists and field levels"): there the highest matching level
applies unless one says `hidden`, and a create or update decision's rule
field lists bound the keys a write may send.

- **Only the keys a write submits are checked.** A `PUT` that sends `title`
  is not stopped by a field it did not send, however restricted that field
  is. A key that is sent is checked even when its value is unchanged or
  blank (`{"secret": ""}` is refused where the field is `read`).
- **Create is checked too**, against the keys of the new record, with
  `owner` evaluated on the record being created. The refusal is `403` with
  `"code": "forbidden"` and `"denied_fields": [...]`; nothing is written.
  One declared exception: a field with `"set_on_create": true` may be sent in
  the create by a subject for whom it is `read` (never `hidden`), so a
  customer can enter a deposit that only staff may change afterwards. On
  update the key plays no part
  ([validation-and-logic.md](validation-and-logic.md#upper-bounds-dates-and-fields-set-once)).
- **The most restrictive access across ALL of a subject's matching
  principals wins, in either direction.** A field set `{"owner": "edit",
  "role:auditor": "read"}` is read-only for a person who is both the row's
  owner and an auditor: holding the extra role takes edit rights away. There
  is no "most specific wins" and no way to say "owner overrides role". Give
  a person who must edit their own rows a role set that does not also appear
  in the field's restricted list, or restrict by `default` and list who may
  edit.
- **An allow rule's `fields` and `denied_fields` apply to reads only.** They
  remove keys from what a read returns (and from what can be filtered on);
  they do not stop a write that sends those keys. The answer to a create,
  update or delete is the row as the writer's own `GET` shows it, so it
  leaves those keys out too (docs/http-api-contract.md, "Write answers").
  To stop writes to a field, use the field's schema `permissions`.
- **A transition guard's `when` is equality only.** A guarded move's `when`
  is the row-filter language over the record's current values with the
  closed set of subject variables (`$user_id`, `$account_id`, and the
  project and shared-record sets). Each `when` value is a single string, a
  literal or one of those variables, compared for equality: no `ne`, `in` or
  other operators, so a guard cannot say "not your own row". To let only a
  role make a move, name it as the guard's `principal` ("Transition guards
  that name a principal"); before A6 that took a field permission or a
  pre-write hook.

### Notifications, activity feeds and history lines

With enforcement on (`DBBASIC_ENABLE_PERMISSION_ENFORCEMENT`, the mode
`/permissions/status` calls "enforced"; the daemon reads the same setting
through `object_access.enforcement_enabled`), anything shown to a user that
is built from a change to a record follows the same read decision as the
record, for that user, on that row, at the moment it is built. With
enforcement off or audit-only the record API serves that user every row and
field, so notifications and history lines are delivered whole, exactly as
before; if the mode cannot be determined, notifications are not delivered. Fields a rule's `fields` / `denied_fields` or the
schema's field `permissions` hide from them are left out, and a change that
touched only such fields produces nothing for them.

- **Notify rules** (`app-notify`, in-app and email), with enforcement on. A recipient gets a
  notification only if they are an active user who may read the row; its
  text is rendered from the row as that user may read it, so a template's
  `{salary_band}` renders empty for someone who cannot read it. A rule whose
  `match` names a field the recipient cannot read does not fire for them
  (firing would tell them the value). An update none of whose changed fields
  they can read notifies them of nothing. An unknown recipient id, an
  inactive user, or an unreadable policy delivers nothing. The check is made
  when the daemon processes the change, not when the rule is written.
- **Declared attention counts** (a package's `attention` entry with
  `collection` + `where`, shown on the home page and the menu), with
  enforcement on. The count, and the sums, ages and sub-counts of its
  detail sentence, are computed from each row as the viewer may read it. A
  row they may not read is not counted. A `where` condition on a field they
  cannot read is false for that row, so the count means "rows where this
  field, which you can see, matches" and is `0` for someone who cannot read
  the field at all. A sum or age adds nothing from a row whose field is
  hidden, and a detail part that depends on a field hidden in every counted
  row is left out of the sentence, zero or not. With enforcement off the
  counts are row-level, as before; if the mode cannot be determined nothing
  is counted. Counts are computed on each page view, so there is no stored
  number to go stale. A code provider's number (`object_id`) is not
  per-viewer: it is shown only to a viewer who reads every row of each
  collection in its `reads`, and, with enforcement on, from whom no schema
  field permission of those collections could hide a field
  ([package-authoring.md](package-authoring.md#who-sees-a-providers-number)).
- **`GET /api/activity`** (a user's own recent changes): with enforcement on,
  an entry's title comes from the fields the caller may read; a row they may
  not read is titled by its id.
- **`action_counter_history`**: before/after snapshots and `changed_fields`
  carry only the fields the caller may read.
- **Realtime (`/ws`)** sends only collection, id and action, after a read
  check on the row. It does not look at which fields changed: a reader of a
  row is told the row changed even when only a field they cannot read did,
  exactly as the row's `rev` tells them on the next read. That the row
  changed is treated as visible to anyone who can read the row; which field,
  and to what, never is.
- **Admin routes** (`/collections/{c}/changes`, `/admin/changes`, the event
  log, subscriptions) are admin-token only and show everything, including
  `changed_fields`.

Known limits: a notification already stored in `notifications` was rendered
for its recipient when it was written; if their access to the row or field
is narrowed afterwards, the stored text stays as it was. Nothing re-renders
or purges stored notifications on a permission change.

### Comment moderation

Both comment collections are moderated by one role, `moderator`, and
nobody else: app-thread's `thread_comments` (statuses `published`,
`pending`, `flagged`, `removed`) and app-worker's guestbook
`profile_comments` (`pending`, `approved`, `rejected`). The admin token is
not a moderator. It is built from the pieces above, and the limits above
are why it has the shape it has:

- **A rule lets a moderator reach every comment.** Each package ships
  `role:moderator` `read` (pending, flagged, removed and rejected rows
  included: the pending ones are the queue) and `update`, with no row
  filter. No `delete`: a moderated comment is removed or rejected by its
  status, not erased.
- **Field permissions make `status` the only thing that update can
  change.** An allow rule's `fields` do not restrict writes, so the other
  client-writable fields (the text, the author's name and URL, the thread
  or profile a comment hangs off, the reply target, `owner_id` on the
  guestbook) say `{"owner": "edit", "role:admin": "edit",
  "role:superuser": "edit", "default": "read"}`: the comment's author and
  admins edit them, everyone else (moderators included) reads them. A
  moderator's `PUT` that sends any of them is `403` with `denied_fields`,
  and nothing is written, status included. A change of owner is refused
  before that anyway ("Changing who owns a record"). Server-owned fields
  (`created_at`, `edited_at`) were never writable by a client.
- **`status` says `{"owner": "read", "role:moderator": "edit", "default":
  "hidden"}`.** The author reads their own comment's status and cannot set
  it; a moderator edits it on other people's comments; on a moderator's own
  comment both entries match and the more restrictive, `read`, wins, so
  **nobody approves their own comment**. Everyone else (other users,
  visitors, the admin token) does not see the field at all; the read rules
  give them only published or approved rows.
- **The moves are the schema's `transitions` map**, unguarded:
  `thread_comments` pending to published (approve), flagged or removed
  (reject); published to flagged or removed; flagged to published or
  removed; removed is final. `profile_comments` pending to approved or
  rejected; approved to rejected (un-approving); rejected is final. Nothing
  moves back to pending. Any other move is `400`.
- **Moderators have a queue on the home page**: the declared attention
  counts `thread_comments_to_moderate` and `profile_comments_to_moderate`
  count other people's pending comments the viewer may read, so they are
  zero for everyone who is not a moderator (or an admin, who reads every
  row). Each count opens a seeded page listing the pending comments
  oldest first, `/comments/pending` and `/guestbook/pending` (app-views
  list views; site routes must be on, `DBBASIC_ENABLE_SITE_ROUTES=true`).
  The page lists, it does not decide: a decision is a `PUT` of `status`
  over the record API. It also lists the moderator's own pending comments,
  which the count leaves out (a list's `where` cannot say "not mine"); to
  anyone who may not filter on `status` (authors, other users, visitors)
  it says "Not available". The same queue over the API is
  `GET /collections/<collection>/records?status=pending`.

What changes for whom, against app-thread 0.1.1 and app-worker 0.1.2:

| Caller | Before | After |
|---|---|---|
| the author | reads their comment and its status in any state; edits its text; cannot set status | the same |
| a moderator, someone else's comment | thread: reads it, status included, cannot update it. Guestbook: approved rows only (with their status), cannot update | reads it in any state with its status; moves status along the map; cannot change any other field or delete it |
| a moderator, their own comment | reads it, edits its text, cannot set status | the same |
| another signed-in user | thread: published rows; guestbook: approved rows; no status, cannot update | the same |
| a visitor | thread: nothing; guestbook: approved rows, no status | the same |
| the admin token | reads every row, status hidden; edits the text; cannot set status | the same |
| anyone else an operator's own rule lets update other people's comments (a role other than `moderator`, `admin`, `superuser`; also a custom name in the policy's `admin_roles`) | could change any field | can change none of the fields above (they are `read` for it) |

On upgrade, reinstall both packages (`POST /packages/app-thread/install`
and `/packages/app-worker/install` with `{"allow_replace": true}`): the
moderator rules are added and nothing is retracted. Then give the role to
whoever moderates, `PUT /identity/users/{user_id}/roles` with
`{"roles": [..., "moderator"]}` (it takes effect on their next request).
The guestbook's commenters' rule keeps its old `reason` text on an upgraded
box, because an upgrade matches rules on everything but `reason`; edit it
in the policy if the stale wording bothers you.

**An AI agent that moderates is a user with the moderator role and an API
key, not the admin token.** Create a user for it (`POST /identity/users`
with `"roles": ["moderator"]`), mint it a key (`POST
/identity/users/{user_id}/api-keys`), and give the agent that key. It then
works the queue exactly as a person would (`GET ...?status=pending`, `PUT
{"status": "approved"}`), can do nothing else a moderator cannot, is recorded
under its own user id in the change history, and is switched off by revoking the key
or the role. The admin token would be the wrong credential twice over: it
reaches every collection on the box, and it cannot moderate at all
(`status` does not name it).

## Subscription And Temporary Access

Subscriptions can be broad:

```python
PermissionPolicy(access_mode="subscription")
```

Or plan-specific:

```python
PermissionRule.allow(
    "subscription:pro",
    ["read"],
    collection="premium_reports",
)
```

Temporary pay-per-view style access is a time-boxed grant:

```python
PermissionRule.allow(
    "user:42",
    ["read"],
    object_id="reports_market_snapshot",
    valid_from="2026-06-01T00:00:00Z",
    expires_at="2026-07-01T00:00:00Z",
)
```

If access should be consumed after one or more views, that should be tracked by
an entitlement or ledger object. The permission rule says access is possible;
the ledger object records purchases, consumption, refunds, and audit history.

For HTTP APIs, missing or expired paid entitlement should map to:

```text
402 Payment Required
```

That is different from:

- `401 Unauthorized` - the server does not know who the user is yet.
- `403 Forbidden` - the server knows the user, but the user is not allowed.
- `402 Payment Required` - the user may be allowed after subscription,
  purchase, credit, or another payment entitlement.

## Scroll Contract

Scroll should eventually call a server endpoint that exposes the same decision
shape:

```json
{
  "allowed": true,
  "reason": "sales reps only see own contacts",
  "code": "allowed",
  "http_status": 200,
  "row_filter": {"owner_id": "$user_id"},
  "fields": null,
  "denied_fields": []
}
```

That lets Scroll show permission previews, generated matrices, "test as role",
and AI-generated rules without becoming the authority.
