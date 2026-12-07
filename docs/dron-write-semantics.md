# DRON write semantics

What an engine does with one create, one update or one delete of one record,
in what order, and what it answers when it refuses. It is written for someone
building a second engine: given the same installed declarations and the same
request, that engine should reach the same verdict and answer with the same
status and `code`.

It describes the engine in this repository as it is today, including the
parts listed under [Open questions](#open-questions), which may change. The
code is the source of truth; where this page and the code disagree, a test
fails. Every numbered statement (**S1.**, **S2.**, ...) is pinned by a test:
`tests/test_dron_write_semantics.py` names the statements each of its tests
pins, and statements an older test already pinned are listed with that test in
the [table at the end](#statements-pinned-by-older-tests).
`test_every_statement_in_the_document_is_pinned` holds the two together.

The requests are the record API: `POST /collections/<c>/records`,
`PUT /collections/<c>/records/<id>` and `DELETE /collections/<c>/records/<id>`,
with permission enforcement on unless a statement says otherwise. "Storage
writers" are in-process callers of `object_records` (actions, the daemon,
imports, the rollup refresh); [S55](#locks-and-who-is-checked) says which
checks they skip.

The DRON declarations involved are in [dron.md](dron.md); the permission model
is in [permissions-model.md](permissions-model.md).

## 1. Values: missing, null, blank

**S1.** A record body is a JSON object of scalar values. `null` is stored as
the empty string; a string, number or boolean is stored as its text, so JSON
`true` in a text field is `"True"` and JSON `1.0` is `"1.0"` (which an
`integer` field refuses). An array or object as a value is refused: `400`
`Record field value must be scalar or null: <name>`. On create, an `id` that
is missing, `null` or `""` is replaced by a new UUID4.

**S2.** On create, a field's `default` fills a value that is missing, `null` or
`""`. A value of spaces is a value and is kept. Defaults never apply on
update: an update that sends `null` or `""` stores `""`.

**S3.** What counts as blank depends on the check:

| Check | Blank means | A value of spaces |
|---|---|---|
| `required` | missing, `null`, `""`: `400 Record field '<f>' is required` | satisfies it |
| `validation.required_when` | missing, `null`, `""` or spaces only | is blank |
| type, `enum`, bounds, `pattern`, relation existence | `""` is not checked at all (leave it to `required`) | is a value: a number field answers `must be a number`, a relation answers `relation value is not a valid record id` |
| `unique` | a key field blank after trimming: the row has no key and is exempt | is blank |
| `relation.requires` | blank after trimming: not asked | is blank (and validation then refuses it, row above) |
| `transitions` | a blank stored value may move to any value; moving to `""` is a move like any other and must be listed | |

**S4.** Values are stored as sent, untrimmed and unnormalized (`" 5 "` in a
number field, `"+15"` in an integer field), except booleans, which are stored
as `"true"` or `"false"` whatever spelling was accepted. Formulas read the
stored text as numbers.

**S5.** A key the schema does not declare is stored and returned, and no check
reads it.

**S6.** A `date` value is whatever the host Python's `date.fromisoformat`
accepts, a `datetime` value whatever `datetime.fromisoformat` accepts after a
trailing `Z` is read as `+00:00`. A `datetime` field accepts a date alone; a
`date` field refuses a time. The compact form `20260101` is accepted
([open question](#open-questions)).

## 2. A create, in order

The first check that refuses ends the request; nothing after it runs.

| # | Step | Refusal |
|---|---|---|
| 1 | Parse the body: a non-empty JSON object, field names without surrounding whitespace, scalar values (S1) | `400`, no `code` |
| 2 | If the caller is signed in, the schema declares `owner_id` and the body's is blank: set it to the caller | |
| 3 | Permission to `create` the record as sent (row filters read it) | `403 forbidden`; `503` if the policy cannot be read (S11); `401` if enforcement is off (S12) |
| 4 | An `owner_id` naming someone else needs an admin role or an `on_behalf` grant | `403 forbidden`, `"field": "owner_id"` |
| 5 | Field permissions on every key sent (a `set_on_create` field may be sent where it is `read`, S23) | `403 forbidden`, `"denied_fields"` |
| 6 | `relation.requires` on every pointer with a value | `400` as if missing, `403 forbidden` with `"field"`, `503`/`500` |
| 7 | `hooks.before_write` (action `create`) | its `4xx`/`503` with `hook_rejected`; `500 hook_failed` |
| 8 | Storage, before the lock: id format, `default`s, storable (no NUL, valid UTF-8, size), the `created_at` stamp, the row's own rollups then formulas, validation field by field in declared order, then `required_when`, then booleans made canonical | `400`, no `code` |
| 9 | Under the lock: the id must be new | `409`, no `code` |
| 10 | Under the lock: `unique` | `409 unique_violation` |
| 11 | Under the lock: `locked_checks` | `409 check_refused` (or the check's `4xx`), `503 check_unavailable`, `500 check_failed` |
| 12 | Write the row, the unique index and the change-log entry; refresh parents' rollups (S74); release the lock; publish the change event; answer `201` | |

**S10.** A create's body is parsed (step 1) before anyone is asked whether the
caller may write, so a malformed body is a `400` even for a caller who would
get `403`. An update asks the collection-level permission question first
(step U1 below), so the same body there is a `403`.

**S11.** Under enforcement, a permission policy that cannot be read refuses
every create, update and delete with `503`, and nothing is written.

**S12.** With enforcement off, only the admin token writes; any other caller
gets `401 Unauthorized`. Under enforcement the admin token is a subject holding the admin role, which every
rule allows; the checks after step 3 still apply to it except where S13 says.

**S13.** Ownership: a signed-in create that leaves `owner_id` blank is owned by
the caller (step 2). An `owner_id` naming someone else is refused, not
rewritten (step 4), unless the caller holds an admin role or an allow with
`"on_behalf": true` covers this create. On update, sending an `owner_id`,
`user_id` or `created_by` that differs from the stored one needs the same (step
U5 below), whether or not the schema declares the field: each names an owner to
the owner rules, the owner fallback and an `owner` transition guard. The admin
token and a value sent back unchanged are exempt. On create only `owner_id` is
checked (step 4).

**S14.** Field permissions are asked of the keys a write sends, even unchanged
or blank, and only under enforcement. Under enforcement they bind the admin
token too (`403 forbidden` with `denied_fields`); with enforcement off the
same request from the admin token is accepted ([open
question](#open-questions)).

**S23.** A field that declares `"set_on_create": true` is the one exception to
S14, and only at step 5 of a create: a caller for whom the field's
permissions answer `read` may send it. `hidden` is still refused, a field
without the key is judged as S14 says, and on an update (U6) the key plays no
part: the same caller sending the same field gets `403 forbidden` with
`denied_fields`. A create whose id exists is still the `409` of step 9, so the
allowance never rewrites a stored value. The key is refused when the schema
loads unless it is `true` or `false`, the field's `permissions` give somebody
`read`, and the field is not computed, read-only, `id`, an owner field
(`owner_id`, `user_id`, `created_by`), a field with `transitions`, or a field
a `locked_when` rule reads in its `when` (a record could be created already
locked). Storage writers are not asked about field permissions at all,
so the key means nothing to them.

**S15.** `relation.requires` reads the target under the same policy for the
same caller. A target the caller may not read gets the same `400 Record field
'<f>' references a missing record: <c>/<id>` a missing target gets (no
oracle); one they may read but not `update` (when `requires` is `update`) gets
`403 forbidden` with `"field"`. A missing target passes this step and is
refused by validation (step 8). Only under enforcement.

**S16.** The pre-write hook runs after every permission question and before
validation: it is handed the record as sent (no defaults, no computed values)
and its transform is what is then defaulted, computed and validated. A write
refused before step 7 never reaches it; a write it lets through can still be
refused after it.

Before that walk, a schema that says `"additional_fields": "refuse"` refuses
(`400`, no `code`) a write that sends a key other than `id` and its declared
fields; without the key such a field is stored unchecked
(`tests/test_config_warnings.py::test_additional_fields_refuse_refuses_a_write_that_names_an_undeclared_field`).

**S17.** Validation walks the declared fields in declaration order. For each:
a computed or read-only field that was sent is refused (S73); then `required`;
a blank value stops there (S3); otherwise its type, `enum`, `validation` rules
and relation existence are checked. `required_when` is judged after every
field has passed. The first failure is the answer.

**S18.** A duplicate id is found under the lock, after validation: a create
with a taken id and a bad value answers `400` for the value; with a taken id
alone, `409 Record already exists: <c>/<id>` with no `code`. It is found before
`unique`.

**S19.** The hook's contract: it may allow (`None`), transform (return the
record) or refuse (`{"error": ..., "status": ...}`). A refusal's status is
relayed when it is a `4xx` or `503` and is `400` otherwise, with
`code: hook_rejected`. A hook that is declared but missing, raises, or answers
outside the contract fails closed: `500 hook_failed`. A transform may not
change `id`, `owner_id` or read-only fields. On delete a transform is not an
answer. Storage writers never run hooks.

## 3. An update, in order

| # | Step | Refusal |
|---|---|---|
| U1 | Permission to `update` the collection at all (no record yet) | `403 forbidden`; `503` (S11); `401` (S12) |
| U2 | Parse the body (S1) | `400` |
| U3 | Look the record up | `404 Record not found: <c>/<id>`, no `code` |
| U4 | Permission to `update` the stored row; under enforcement, also the row as it would be (stored row plus changes) | `403 forbidden` |
| U5 | A changed `owner_id`, `user_id` or `created_by` (S13) | `403 forbidden`, `"field"` naming it |
| U6 | Field permissions on every key sent | `403 forbidden`, `"denied_fields"` |
| U7 | `relation.requires` on every pointer whose value changes | as create step 6 |
| U8 | `hooks.before_write` (action `update`, with `existing` and `changes`) | as create step 7 |
| U9 | Storage: an `id` in the body that differs from the URL's | `400 Record id cannot be changed` |
| U10 | Under the lock: read the row again; gone | `404` |
| U11 | Under the lock: `If-Match` / `expected_rev` against that row; then that row against the row U4-U8 judged (S52) | `409 conflict` |
| U12 | Under the lock: merge the changes, recompute rollups and formulas, validate the whole row (S17, S80) | `400` |
| U13 | Under the lock: storable | `400` |
| U14 | Under the lock: `transitions` (S27) | `400`, or `403 forbidden` for a guard (a create is judged the same way, for anyone but the admin token, before step 9) |
| U15 | Under the lock: `locked_when` | `409 record_locked`, `"fields"` |
| U16 | Under the lock: `unique` | `409 unique_violation` |
| U17 | Under the lock: `locked_checks` | as create step 11 |
| U18 | Write, index, change log, rollup refresh, release, publish; answer `200` with the record and its `_rev` | |

**S20.** The steps run in the order of the table: a caller with no update
grant at all gets `403` for an id that does not exist; a missing record is a
`404` whatever the body's values are; a stale revision is a `409 conflict`
before the body's values are validated; a bad value is refused before a
transition, a transition before `locked_when`, `locked_when` before `unique`,
and `unique` before a locked check.

**S21.** A caller whose grant is row-filtered (for example "own rows") passes
U1, so on update and delete they get `404` for an id that does not exist and
`403` for one that exists and is someone else's. A read answers `404` for both
([open question](#open-questions)).

**S22.** An update that sends `{}` is `400 Record payload must not be empty`.
An `id` equal to the URL's is accepted and ignored.

**S27.** `transitions` are checked on update, and on a create by anyone but the
admin token or a trusted writer. A create sent through the record API (`POST`
on `/collections/{c}/records` and `/admin/collections/{c}/records`, so the
MCP `create_record` tool and a file upload too) is judged as the move from
the field's default to the value sent: a value equal to the default, or a
field not sent, is no move; any other is listed under the default or is `400`
(unlisted), and a guard on it (`when` against the incoming row with the state
field at its default, `principal` against the caller) that is not met is
`403 forbidden`. `owner` on a create matches only when the new row would be the
caller's: some owner key (`owner_id`, `user_id`, `created_by`) names them and
none names anyone else; otherwise nobody owns it yet. On a create, `when` is judged
against the incoming row, which the creator writes: `when: {assigned_to:
$user_id}` is met by sending `assigned_to` as oneself, so a `when` on a field
the creator supplies is not a restriction on a create (use a `principal`). A
field with no default starts blank, and a blank value is judged the same way on
create and on update: the map's `""` key lists the moves out of blank, guards
included. Without one, a map with no guard lets blank move anywhere, as it
always did; a map with a guard moves from the field's default when it has one
(a row stored blank before the default existed is read as sitting at it); and
with no default it refuses any non-blank start for a non-admin caller (`403`:
list the allowed starts under `""`). A schema like that, a guard and neither a
`default` nor a `""` key, is refused when it is saved or installed; one already
stored still loads and refuses at the write. The check runs
after the schema checks and before the `require` row check, `unique` and
`locked_checks`, as an update orders it, so a state the map refuses is the
map's `400` even when a `locked_check` would also refuse it. The admin token
(`_request_is_operator`, the exemption U5 uses) is not judged: back-office
entry may start a row in any value the `enum` allows. A trusted storage
create (package objects, hooks, the daemon, import, seeds) passes no subject
and may start in any value the `enum` allows; one that passes
`**access.transition_guards()` is judged as the record API is. On update, a value that does not change is no
move, and a blank stored value is judged as a start when the field's map carries a guard and otherwise may move anywhere. States are compared in their
stored form, so a boolean's `"yes"` is the move to `"true"`. Otherwise the new value must
be listed under the stored one: an unlisted move is `400 Record field '<f>'
cannot move from '<a>' to '<b>' (allowed: <list or none>)`. A guarded entry
`{"to", "when"}` is allowed only when `when` matches the STORED row for the
caller (the row-filter language, S92); a guard that fails is `403 forbidden`
`... for this subject (allowed: ...)`. A guarded entry may also name a
`principal` (DRON A6) in the permission rules' grammar; the move is then
allowed only when the principal matches the caller AND `when` holds. `owner`
is the STORED row's `owner_id`, `user_id` or `created_by` under both combining
modes, with no owner fallback; an anonymous caller matches only `public`;
roles are the caller's own and those the policy's `user_roles` gives them. The
admin token (`user:admin` with `role:admin`) is a caller like any other here:
a guard that does not match it refuses it, and an admin role matches only a
guard that names it. Storage writers are not asked guards, only the map; a
package object asks them by passing `object_access.Access.transition_guards()`.
A move listed more than once where any of its entries names a principal is
refused when the schema is saved or installed, as is a principal holding white
space or a control character; a boolean's map is stored canonical, so `"yes"`
and `"true"` are one move there.

## 4. A delete, in order

**S30.** A delete runs: permission to `delete` the collection at all; look the
record up (`404`); permission to `delete` the stored row (`403 forbidden`);
`hooks.before_write` with action `delete` (`hook_rejected` / `hook_failed`);
then under the lock: the row again (`404`), the row against the row the
permission and the hook judged (`409 conflict`, S52), `locked_when` (`409
record_locked` with `"fields": []` unless the rule says `allow_delete`), the
unique index releases the row's keys, `locked_checks` selected for delete;
then the tombstone, the change log, the rollup refresh, the event, and `200`
with `"deleted": true`. Nothing checks whether other rows point at the record
(S54).

## 5. Inside the lock, and which refusal wins

**S40.** A write takes, in this order: the check locks its plan names (the
`lock` of this collection's checks, of checks that read this collection, and
of its rollup parents' checks), in sorted name order, then the collection's
file lock. Under the lock, for create: duplicate id, `unique`,
`locked_checks`. For update: the row again, revision, the judged row (S52),
validation, storable, transitions, `locked_when`, `unique`, `locked_checks`.
For delete: the row again, the judged row, `locked_when`, `locked_checks`.
Everything else runs before the lock.

**S41.** One request gets one refusal: the first step, in the order above,
that refuses. Checks never accumulate; a client fixes one thing and may be
refused for the next.

**S42.** A locked check's contract: it is called only for the actions its `on`
selects (S80 for update) and answers `None` or `{}` to allow, or
`{"error", "status"}` to refuse: `409 check_refused` by default, the `4xx` it
names, or `503 check_unavailable`. Any other answer, a raise, or a write from
inside the check is `500 check_failed`; a check object that is not installed
is `503`. Every refusal names the entry in `"check"`. A check lock not
acquired within `DBBASIC_CHECK_LOCK_TIMEOUT_SECONDS` is `503
check_unavailable`.

**S43.** `unique`: key values are compared trimmed, and case-folded when
`ignore_case`; a blank key is exempt, a blank `scope` value is a value. Only a
key the write newly takes is checked: an update that keeps its own key is
never refused, so duplicates that existed before the constraint stay editable.
The refusal is `409 unique_violation` with `"fields"` and `"scope"`, never the
id of the row holding the key.

**S44.** `locked_when`: a rule applies when the STORED row (read under the
lock) matches its `when`. A change is a submitted field whose text would
differ; a field sent back unchanged is no change; computed and read-only
fields are never frozen; a field the schema does not declare is frozen like
any other. `except` lists what stays editable, `fields` what is frozen. Every
matching rule applies. A delete is refused unless the rule says
`allow_delete`. Nobody is exempt, the admin token included.

## 6. Locks, and who is checked

**S52.** The row permission (U4), the owner change (U5), field permissions,
`requires` and the hook are judged on a row read before the lock (they read
the policy and other collections and run the package's hook, none of which
runs under a collection's lock). The write carries a fingerprint of that row
(an unkeyed hash of every stored field; it never leaves the server and is not
the `_rev` a client is given, S56) and, under the lock, refuses when the row there is
any other: `409 conflict`, `Record <c>/<id> changed while this request was
being checked; read it again and retry.`, and nothing is written. So a row
given to someone else, or changed by the hook's own writes, between the
gates and the write is not written by a request judged on the old row; a
retry is judged on the row as it now is. This holds for update and delete
through the record API, through the file routes (`/api/files`, WebDAV)
that use the same gates, and for revoking a grant (`DELETE /api/share/{id}`:
its own owner, granter or admin rule stands in for the two permission
questions; the hook, this fingerprint, the locks and the change event are the
delete's, S30). Storage writers pass no fingerprint. A change to a
relation's target (rather than this row) in between is not seen (S54).

**S53.** `locked_when`, transitions and the revision are judged on the row
read under the lock, for every writer. A storage writer whose edit overlaps
an approval is refused as an edit to an approved row (`record_locked`); a
record API request is refused first as a changed row (S52: `409 conflict`),
and its retry as an edit to an approved row.

**S54.** A relation's target is checked for existence without the target
collection's lock, and deleting a record checks nothing about rows pointing
at it. A row can therefore come to point at a deleted record; when it does,
every later update of that row is refused (`400 ... references a missing
record`) until the pointer is cleared, whatever the update changes.

**S55.** Storage writers skip every step before storage: permissions, owner,
field permissions, `requires`, the hook, and transition guards. They do not
skip storage: validation, the transition map, `locked_when`, `unique` and
`locked_checks` apply to them.

**S56.** The `_rev` a caller is given (a record `GET`, a list's `revs`, an
update's answer) is an HMAC-SHA256 of the collection and the whole stored row
under a key only the box holds (`<data dir>/record_rev/secret.key`, made on
first use). It changes when any stored field changes, fields the caller cannot
read included, so a partial update with `If-Match` is refused (`409
conflict`) after a change its writer could not see: a writer cannot tell
whether its edit depended on it, and the field may feed a formula, a
`locked_when` or a transition. That a row changed is all a rev says; it cannot
be computed or tested from a guess of a field's value, and two rows never
share one. `If-Match` / `expected_rev` from a client are compared against it
under the lock (U11), never against the unkeyed fingerprint of S52, which a
client sending is a stale revision. A row that comes back to exactly an
earlier stored state, every field included, gets its earlier `_rev` back.

## 7. What a refusal guarantees

**S60.** A refused write changes no record, no change log, no index, no
parent's rollup, and publishes no event. What it may leave: lock files, a
permission audit line, and the hook's own execution-log line when the hook ran.

**S61.** The answers, for a second engine to match:

| Refusal | Status | `code` | Other keys |
|---|---|---|---|
| malformed body, invalid value, read-only sent, `required`, `required_when`, missing or unreadable relation target, unlisted transition, id changed | 400 | none | |
| not the admin token, enforcement off (S12) | 401 | none | |
| not permitted, owner change, field permission, `requires` not updatable, transition guard | 403 | `forbidden` | `denied_fields` or `field` where named |
| record not found | 404 | none | |
| duplicate id | 409 | none | |
| stale revision, or the row changed after its gates judged it (S52) | 409 | `conflict` | |
| `locked_when` | 409 | `record_locked` | `fields` |
| `unique` | 409 | `unique_violation` | `fields`, `scope` |
| locked check refuses | 409 or its 4xx | `check_refused` | `check` |
| hook refuses | its 4xx, or 503 | `hook_rejected` | |
| hook broken | 500 | `hook_failed` | |
| locked check broken | 500 | `check_failed` | `check` |
| locked check cannot decide, or its lock is busy | 503 | `check_unavailable` | `check` |
| policy unreadable | 503 | | |

Every error body is `{"status": "error", "error": <sentence>, ...}`.

## 8. Computed fields, formulas and rollups

**S70.** A row's own derived values are computed after `default`s and the
`created_at` stamp and before validation: rollup fields first (from the child
rows as they are then), then formulas (which may read the fresh rollups). An
update computes them on the merged row, so every update recomputes them. The
hook runs before all of this: on create it sees none of it, and what it
returns is what is computed.

**S71.** Formula arithmetic is exact (integers and decimals, an integer
division rounding half up). A formula that cannot be evaluated (a blank or
non-numeric operand, a division by zero) stores `""` and the write succeeds.

**S72.** A computed result is validated like a sent value: a formula whose
result breaks its own `validation` refuses the write (`400`), and a blank
result is not checked.

**S73.** A client may not send a computed or read-only field, even blank:
`400 Record field '<f>' is computed or read-only and cannot be written`.

**S74.** After a child's write lands (still under its lock), each parent the
old or new row points at has its rollup fields recomputed through an ordinary
storage update of the parent (actor `system:rollup`): the parent's validation,
`locked_when` (which never freezes a rollup), `unique` and `locked_checks`
apply.

**S75.** A child's create, update (including a move to another parent) and
delete each bring their parents' rollups current, and a parent formula over a
rollup sees the new value.

**S76.** A parent refresh that is refused or fails is dropped: the child's
write stands and answers success, and the parent keeps its old value with
nothing recorded ([open question](#open-questions)).

## 9. A partial update

**S80.** An update sends some fields. The row it would store is the stored row
(read under the lock) with the sent fields replaced, then recomputed. Each
check reads that differently:

| Check | Looks at |
|---|---|
| validation (type, bounds, `required`, relation existence, `required_when`) | every declared field of the whole row: a stored value that breaks a rule tightened since, or a pointer whose target is gone, refuses an update that does not touch it |
| read-only / computed sent | the keys sent |
| field permissions | the keys sent, changed or not |
| owner change | `owner_id` when sent and different |
| `relation.requires` | pointers whose text differs from the stored one |
| `transitions` | the field's stored and new text |
| `locked_when` | keys sent whose text differs (S44) |
| `unique` | keys the update newly takes, compared trimmed and folded (S43) |
| `locked_checks` | run when any value of the row, computed ones included, would differ (or, with `on.update` a list, one of those fields); then handed the whole row |
| `If-Match` / `expected_rev` | the whole stored row, fields the writer cannot read included (S56) |

## 10. Clocks and time zones

**S90.** A schema field named `created_at` of type `date` or `datetime`
that a create does not send is stamped from the UTC clock, whatever the
server's zone: a `datetime` as ISO 8601 with `Z` (microseconds when non-zero),
a `date` as the UTC date. A trusted writer with `preserve_read_only` may set
it.

**S91.** A rule's `valid_from` is inclusive and `expires_at` exclusive,
compared with the current UTC time. A bound without an offset, a date alone
included, is read as UTC; the server's zone plays no part.

**S92.** An ordered condition (`gte`, `lte`, `gt`, `lt`) in a row filter,
attention count or list filter compares as numbers when both sides parse as
numbers, else as instants when both parse as ISO dates or datetimes, else as
text when the bound is plain text (neither a number nor a date). Dates and
datetimes are read as S91 reads a rule's window: a trailing `Z` is UTC, a
value without an offset is UTC, and a date alone is UTC midnight; the
server's zone plays no part. So a date bound and a `created_at` stamped with
`Z` (S90) compare: a deny on rows before a date refuses them, and an allow
after a date grants them. A transition guard's `when` takes equality
conditions only (its `principal` is not a condition: S27). `eq`, `ne` and `in` compare text.

**S93.** `older_than_days` ages a date alone in calendar days against the
server process's local date, and a datetime in elapsed days from the current
UTC time (a datetime without a zone is UTC). A blank or unreadable value is
never old.

**S94.** The numeric comparison in S92 is a floating-point comparison: two
integers beyond 2^53 that differ can compare equal.

**S95.** An ordered condition that cannot be judged has no answer of its own;
what it means depends on what a match does. It cannot be judged when the
row lacks the field, when the bound resolves to nothing or to a set (a
`$`-variable the caller has no value for, `$accessible_projects`), or when
the bound is a number or a date and the stored value is not one of the same
kind: blank, spaces, or other text. In an allow rule, an attention count or a
list filter it does not match, so it grants, counts and lists nothing. In a
deny rule (and the `owner_fallback` opt-out) it holds, so the deny refuses.
The conditions of one filter are ANDed, so a deny whose other condition is
plainly false (another owner, a status the deny does not name) still spares
the row; a deny that should spare blank rows says so with
`{"op": "ne", "value": ""}` beside its bound.

**S96.** `validation.min` and `max` on a `date`, `datetime` or `timestamp`
field are days, inclusive: a fixed day (`"2026-01-31"`) or `today`,
`today+N`, `today-N` (N whole days, 1 to 9999). `today` is the UTC date of the
server clock at the write, whatever the server's zone; S93's `older_than_days`
reads a date against the local date, so the two differ on a server whose zone
is not UTC. A `datetime` value is compared by its UTC day, and one without an
offset is read as UTC. A bound relative to today is asked of every create and
of an update that would store a different text for the field; an update that
leaves the stored value as it is, sent or not, is not asked, so a record whose
date has passed stays editable. A fixed bound is asked of every write, like a
numeric bound. Every writer meets a fixed bound. A trusted loader (a storage
write made with `preserve_read_only`, and the importer's row check) is not
asked the bounds relative to today, because it replays history whose dates
were written on another day; no HTTP request is such a writer. A `datetime`
whose UTC day falls outside the calendar (`9999-12-31T23:00:00-05:00`) is a
`400`. Anything else under `min` or `max` on
such a field, a date bound on any other field, and two bounds of one kind that
leave no day are refused when the schema loads.

## Open questions

Behaviour found while writing this page that is inconsistent, surprising or
unsafe. None is changed here. Each is pinned as it is today, or, where today's
outcome is unsafe, by a strict `xfail` test asserting the safe outcome, so a
fix shows up as a test to update together with this page.

3. **Pointers can dangle, and then freeze the row (S54, S80).** Relation
   existence is read without the target's lock
   (`object_records._validate_field_relation`); delete
   (`object_records.delete_collection_record`) checks no referrers. Validation
   then judges every pointer on every update
   (`object_records._validate_record_against_schema`), while `requires` asks
   only about changed ones (`object_access.relation_refusal`).
4. **Spaces are blank to some checks and a value to others (S3).** `required`
   uses `object_records._is_empty` (in `_validate_record_against_schema`);
   `required_when` strips (`object_records._check_required_when`), as do
   `unique` (`object_records._unique_key`) and `requires`
   (`object_access.relation_refusal`). A
   `required` text field accepts `"   "`.
5. **The admin token is exempt from some gates and not others (S12-S14,
   S27).** Under enforcement it passes every rule and the owner check
   (`object_server._refuse_owner_change`) but is bound by field permissions
   (`object_server._refuse_denied_fields`, step 5 of `_gated_create` and U6
   of `_gated_update`; no admin case in
   `object_field_permissions.denied_write_fields`) and by transition guards
   (`object_records._validate_field_transitions` waives guards only for a call
   with no subject).
   With enforcement off, field permissions are not asked at all.
6. **Writes tell a row-filtered caller which ids exist (S21).**
   `object_server._record_write_denied_before_lookup` lets any caller with a
   row-filtered grant past the collection check; `_gated_update` (U3, U4)
   and `_gated_delete` then answer `404` for a missing id and `403` for
   someone else's.
   Reads answer `404` for both.
7. **Create and update order their first checks differently (S10, S18,
   S20).** A create parses its body before asking permission
   (`object_server._gated_create`, step 1); an update asks first
   (`object_server._gated_update`, U1). A create validates before looking for a
   duplicate id (`object_records.create_collection_record`); an update looks the row up
   first.
8. **Several refusals carry no `code` (S61).** Validation `400`s, `404`, and
   the duplicate-id `409` (`object_server._CREATE_STORAGE_ANSWERS`) are told apart only
   by status and sentence, so a client (or a second engine's conformance run)
   cannot match them by `code`.
9. **A refused rollup refresh is silent (S76).**
   `object_records._recompute_rollups_for_source` drops any exception from the parent update; the parent's total is stale and
   nothing records it.
10. **"Changed" has five definitions (S80).** `locked_when` compares the sent
    fields' text (`object_records._check_record_locks`); `unique` compares
    trimmed, folded keys (`object_records._unique_key`, in
    `_check_unique_constraints`); `locked_checks` compare every field with
    `None` read as `""` (`object_records._check_selected`); `requires` compares
    a pointer's exact text (`object_access.relation_refusal`); transitions
    compare exact text (`object_records._validate_field_transitions`). Sending `" K1 "` back for `"k1"` is no change
    to `unique` and a change to the others.
11. **Two clocks say what "today" is (S90, S93).** `older_than_days` ages a
    date against the server's local date (`object_attention.count`,
    `_age_days`); a `date` `created_at` is stamped with the UTC date
    (`object_records._apply_auto_created_at`). On a server west of UTC, a row created
    in the evening carries tomorrow's date.
12. **What is a date is whatever `fromisoformat` accepts (S6).**
    `object_records._parse_date` (and `object_permissions._filter_datetime` for
    filters) use `fromisoformat`, which accepts compact and week forms
    (`20260101`, `2026-W01-1`) as well as the usual one. A client may store
    a date its own tools do not read. In a filter, a stored compact date is a
    date.
13. **The admin token and trusted writers are not bound by a lifecycle on
    create (S27).** A create through the record API is judged as the move from
    the field's default, so a caller who may create cannot start a row in a
    guarded final state. The admin token is exempt (as in U5): back-office
    entry creates an order `confirmed` or a subscription `past_due`. A trusted
    in-process create passes no subject and is not judged. A blank value is judged
    like a start on update too (S27), so a guarded field needs a `default` or a
    `""` key; the admin token may still repair a blank row.
14. **Rule comparisons are floating point, formulas are exact (S71, S94).**
    `object_permissions._filter_number` uses `float`.
15. **The hook runs before validation (S16, S60).** It is handed unvalidated
    input (`object_server._gated_create` step 7, `_gated_update` U8) and its execution log records a
    run for a write that validation then refuses.
16. **A rev repeats when a row does (S56).** `_rev` is a keyed hash of the
    row's content, not a write counter, so a row whose fields all return to
    an earlier state (a hidden `status` going `open`, `held`, `open` while
    the visible fields stay put) gets its earlier `_rev` back. A caller who
    noted the rev then learns that the hidden fields are as they were then,
    without learning what they are. A per-row write token stored beside the
    row would close it; it is not built.

## Statements pinned by older tests

| Statements | Test | What it shows |
|---|---|---|
| S13 | `tests/test_create_owner_id.py::test_a_create_without_owner_id_is_owned_by_the_caller` | step 2 |
| S13 | `tests/test_create_owner_id.py::test_a_registered_user_cannot_create_a_row_owned_by_someone_else` | step 4 refuses, never rewrites |
| S13 | `tests/test_create_owner_id.py::test_an_unconditional_update_grant_cannot_change_the_owner` | U5 |
| S13 | `tests/test_create_owner_id.py::test_the_same_grant_still_edits_and_may_send_the_owner_back_unchanged` | an unchanged owner is no change |
| S13 | `tests/test_create_owner_id.py::test_an_admin_may_change_the_owner` | admin exemption |
| S14, S80 | `tests/test_field_permission_semantics.py::test_only_submitted_keys_are_checked_and_create_is_checked_too` | sent keys only, create too |
| S23 | `tests/test_field_rules.py::test_a_customer_sets_the_deposit_when_ordering_and_only_staff_change_it_after` | set at create, `403` on update |
| S23 | `tests/test_field_rules.py::test_a_field_hidden_from_the_creator_is_not_settable_on_create` | hidden is not lifted |
| S23 | `tests/test_field_rules.py::test_a_second_create_on_the_same_id_does_not_rewrite_the_field` | not an update by another name |
| S23 | `tests/test_field_rules.py::test_set_on_create_without_a_read_level_to_lift_is_refused_at_load` | refused at load |
| S23 | `tests/test_field_rules.py::test_set_on_create_on_an_owner_field_is_refused_at_load` | owner fields |
| S23 | `tests/test_field_rules.py::test_set_on_create_on_a_field_that_locks_the_record_is_refused_at_load` | `locked_when` state |
| S27 | `tests/test_dron_guard_principal.py::test_a_principal_that_misses_refuses_even_when_the_when_holds` | a guard's principal is ANDed with `when` |
| S27 | `tests/test_dron_guard_principal.py::test_owner_is_the_stored_rows_owner_and_nobody_else` | `owner` is the stored row's owner keys |
| S27 | `tests/test_dron_guard_principal.py::test_an_admin_role_is_held_to_a_guard_like_anyone` | no admin bypass |
| S27 | `tests/test_dron_guard_principal.py::test_an_anonymous_caller_meets_only_public_guards` | anonymous meets `public` only |
| S27 | `tests/test_dron_guard_principal.py::test_a_move_listed_twice_with_a_principal_is_refused` | refused at save |
| S13 | `tests/test_dron_a6_review.py::test_taking_a_row_by_another_owner_key_is_refused` | U5 covers `user_id` and `created_by` |
| S27 | `tests/test_dron_a6_review.py::test_an_alias_cannot_dodge_the_guard` | states compared in stored form |
| S27 | `tests/test_dron_a6_review.py::test_a_create_into_a_guarded_state_meets_the_principal` | a create is the move from the default |
| S27 | `tests/test_dron_a6_review.py::test_the_admin_token_may_create_in_any_state` | the admin token is exempt (known issue 13) |
| S15 | `tests/test_relation_requires.py::test_the_refusal_is_the_same_answer_a_missing_payment_gets` | no oracle |
| S16 | `tests/test_pre_write_hooks.py::test_denied_write_never_reaches_the_hook` | a refused write never reaches the hook |
| S19 | `tests/test_pre_write_hooks.py::test_hook_reject_status_is_a_4xx_or_503` | relayed or clamped status |
| S19 | `tests/test_pre_write_hooks.py::test_declared_but_missing_or_raising_hook_fails_closed` | `500 hook_failed` |
| S19 | `tests/test_pre_write_hooks.py::test_non_contract_return_fails_closed` | `500 hook_failed` |
| S19 | `tests/test_pre_write_hooks.py::test_hook_transform_persists_and_still_schema_validates` | a transform is validated |
| S19 | `tests/test_pre_write_hooks.py::test_hook_cannot_touch_id_owner_or_read_only_fields` | what a transform may not change |
| S19, S30 | `tests/test_delete_hooks.py::test_a_transform_is_not_an_answer_to_a_delete` | delete contract |
| S30, S43 | `tests/test_unique_constraints.py::test_a_key_given_up_by_an_update_or_a_delete_is_free_again` | a delete releases its keys |
| S19, S55 | `tests/test_pre_write_hooks.py::test_trusted_server_side_writes_bypass_hooks` | storage writers skip hooks |
| S30, S60 | `tests/test_delete_hooks.py::test_a_refused_delete_writes_no_change_log_entry` | nothing written |
| S40 | `tests/test_locked_checks.py::test_a_write_to_a_collection_the_check_reads_waits_for_the_checked_write` | check locks cover what a check reads |
| S40 | `tests/test_locked_checks.py::test_a_check_lock_is_never_waited_for_under_a_file_lock` | check locks before the file lock |
| S42 | `tests/test_locked_checks.py::test_a_check_that_cannot_decide_refuses` | `check_unavailable`, `check_failed` |
| S42 | `tests/test_locked_checks.py::test_a_check_object_that_is_not_installed_refuses` | `503` |
| S42 | `tests/test_locked_checks.py::test_a_busy_check_lock_is_a_503_after_its_timeout_not_a_hang` | lock timeout |
| S42, S80 | `tests/test_locked_checks.py::test_on_selects_which_writes_call_the_check` | `on` |
| S42, S53 | `tests/test_locked_checks.py::test_an_update_is_judged_against_the_row_under_the_lock` | the row under the lock |
| S43 | `tests/test_unique_constraints.py::test_a_blank_key_is_exempt_but_a_blank_scope_is_a_value` | blanks |
| S43 | `tests/test_unique_constraints.py::test_values_are_compared_trimmed_and_case_only_when_asked` | trimming, folding |
| S43, S80 | `tests/test_unique_constraints.py::test_a_record_may_keep_its_own_key_and_change_everything_else` | only new keys |
| S43 | `tests/test_unique_constraints.py::test_declaring_a_constraint_over_existing_duplicates_stops_new_ones_only` | existing duplicates |
| S43 | `tests/test_unique_constraints.py::test_a_violation_over_http_is_a_409_that_names_the_fields_and_no_other_record` | the `409` body |
| S44, S80 | `tests/test_locked_when.py::test_sending_a_frozen_field_back_unchanged_is_not_a_change` | no change |
| S44 | `tests/test_locked_when.py::test_fields_the_server_owns_are_never_frozen` | computed, read-only |
| S44 | `tests/test_locked_when.py::test_a_field_the_schema_does_not_declare_is_frozen_too` | undeclared fields |
| S44 | `tests/test_locked_when.py::test_every_condition_of_a_rule_must_hold_and_every_matching_rule_applies` | every rule |
| S44 | `tests/test_locked_when.py::test_a_rule_may_freeze_fields_and_still_allow_deletion` | `allow_delete` |
| S44 | `tests/test_locked_when.py::test_a_locked_delete_over_http_is_a_409_and_admin_is_not_exempt` | nobody exempt |
| S44, S53 | `tests/test_locked_when.py::test_an_edit_that_overlaps_the_approval_is_judged_against_the_approved_row` | under the lock |
| S55 | `tests/test_locked_checks.py::test_a_storage_level_write_is_checked_and_a_refusal_writes_and_logs_nothing` | storage writers are checked |
| S55 | `tests/test_locked_when.py::test_a_locked_record_refuses_a_change_to_a_frozen_field` | storage writers are checked |
| S56 | `tests/test_rev_oracle.py::test_the_rev_a_get_gives_cannot_be_matched_by_guessing_a_hidden_field` | keyed, no offline guess |
| S56 | `tests/test_rev_oracle.py::test_an_unkeyed_fingerprint_is_not_accepted_as_if_match` | the fingerprint is not a rev |
| S56 | `tests/test_rev_oracle.py::test_a_hidden_field_change_is_a_change_to_the_row` | hidden fields count |
| S56 | `tests/test_rev_oracle.py::test_rows_with_identical_visible_content_do_not_say_whether_hidden_fields_match` | no two rows share one |
| S70, S71 | `tests/test_computed_fields.py::test_formula_computed_on_create_and_recomputed_on_update` | recomputed on update |
| S71 | `tests/test_computed_fields.py::test_broken_formula_yields_empty_and_write_succeeds` | broken formula |
| S71 | `tests/test_computed_fields.py::test_formula_numbers_are_exact_and_an_integer_division_rounds_half_up` | exact arithmetic |
| S73 | `tests/test_computed_fields.py::test_client_still_cannot_submit_a_computed_field` | computed fields |
| S74 | `tests/test_locked_checks.py::test_a_rollup_refresh_runs_under_the_locks_its_write_planned` | refresh under the planned locks |
| S75 | `tests/test_computed_fields.py::test_rollup_updates_on_child_create_update_delete` | create, update, delete |
| S75 | `tests/test_computed_fields.py::test_parent_formula_sees_fresh_rollup_value` | parent formula |
| S80 | `tests/test_validation_exclusive_required_when.py::test_an_update_is_judged_on_the_record_as_it_will_be_stored` | `required_when` on the whole row |
| S91 | `tests/test_object_permissions.py::test_time_boxed_rule_models_temporary_pay_per_view_access` | window ends exclusive |
| S92 | `tests/test_object_permissions.py::test_record_matches_filter_ordered_ops_numeric` | numbers, not text |
| S92 | `tests/test_object_permissions.py::test_record_matches_filter_ordered_ops_dates` | dates |
| S92, S95 | `tests/test_object_permissions.py::test_record_matches_filter_ordered_op_on_missing_field_never_matches` | missing does not match a filter |
| S93 | `tests/test_attention_declared.py::test_older_than_days_ages_a_date_in_calendar_days` | calendar days |
| S93 | `tests/test_attention_declared.py::test_older_than_days_ages_a_datetime_in_elapsed_days_and_an_empty_one_not_at_all` | elapsed days, blank |
| S96 | `tests/test_field_rules.py::test_a_pickup_date_in_the_past_is_refused_on_create_and_nothing_is_written` | `min: today`, inclusive |
| S96 | `tests/test_field_rules.py::test_a_datetime_is_compared_by_its_utc_day` | UTC day |
| S96 | `tests/test_field_rules.py::test_an_old_record_whose_date_has_passed_can_still_be_edited` | only a changed value |
| S96 | `tests/test_field_rules.py::test_a_fixed_bound_is_asked_of_every_write_like_a_numeric_one` | fixed bounds |
| S96 | `tests/test_field_rules.py::test_a_trusted_loader_may_carry_a_past_date_but_not_past_a_fixed_bound` | trusted loaders: fixed bounds only |
| S96 | `tests/test_field_rules.py::test_an_import_of_old_orders_is_not_refused_for_their_dates` | the importer |
| S96 | `tests/test_field_rules.py::test_a_datetime_whose_utc_day_is_off_the_calendar_is_a_refusal_not_a_crash` | `400`, not `500` |
| S96 | `tests/test_field_rules.py::test_anything_outside_the_grammar_is_refused_at_load_naming_the_field` | refused at load |
