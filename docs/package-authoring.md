# Package Authoring

This is the practical guide for building a DBBASIC package: one installable
directory that ships an app piece — objects, schemas, and seed data — without
a deploy pipeline. It is written for humans and AI tools that generate
packages. The runtime contract details live in `runtime-contract.md#packages`;
this page is the authoring workflow.

## What A Package Is

A package is a directory under `packages/` (or `DBBASIC_PACKAGES_DIR`) with a
manifest and package-relative content:

```text
packages/{package_id}/
  dbbasic-package.json
  objects/            # object source files
  schemas/            # collection schema JSON files
  seed/               # initial records TSV files
  permissions/        # declared, not yet installed (merge semantics pending)
  migrations/         # declared, not yet run (run semantics pending)
```

A good package is one app primitive: contacts, notes, tasks, articles,
invoices. Small enough to review, complete enough to install and use.

## The Manifest

`dbbasic-package.json` is plain JSON:

```json
{
  "id": "contacts",
  "name": "Contacts",
  "version": "0.1.0",
  "description": "Contact records with a browse/edit page",
  "compatibility": {"dbbasic_object_server": ">=0.1.0"},
  "dependencies": [],
  "objects": [
    {"id": "contacts_directory", "path": "objects/contacts/directory.py"}
  ],
  "schemas": [
    {"collection": "contacts", "path": "schemas/contacts.json"}
  ],
  "seed": [
    {"collection": "contacts", "path": "seed/contacts.tsv"}
  ],
  "permissions": [],
  "migrations": [],
  "schedules": [
    {"id": "contacts_dedupe_nightly",
     "object_id": "contacts_directory",
     "schedule": "10 6 * * *",
     "description": "Flag likely duplicate contacts overnight."}
  ],
  "nav": [
    {"id": "contacts", "label": "Contacts", "path": "/contacts",
     "blurb": "People, the organizations they belong to, and interactions",
     "surface": "member", "group": "Work", "order": 60}
  ]
}
```

Rules the server enforces:

- `id` must be a safe package identifier; object ids and collection names are
  validated with the same rules as the rest of the server.
- All paths are package-relative. Absolute paths, null bytes, and `..`
  traversal are rejected at parse time.
- Unknown manifest sections are meant to be rejected rather than ignored.
  (The loader does not yet: it skips a section or a key it does not know, so
  a misspelt `schedule` ships nothing and says nothing. The DRON package
  schema, [below](#editor-help-the-dron-schemas), does refuse them, and CI
  validates every shipped manifest against it.)

## What Install Actually Does Today

Installs are deliberately conservative:

- `objects` entries are written under the configured objects root. Existing
  objects require `allow_replace`.
- `schemas` entries are validated and written under `data/schemas/`. Existing
  schemas require `allow_replace`.
- `seed` TSV is **install-once**: it is written only when the target
  collection has no records file yet. On a reinstall or upgrade of a package
  whose collection already holds data, seeding is skipped (reported as
  `status: "skipped"`, `action: "skip"`) — it never overwrites live data, and
  it never blocks the install. This is what makes an in-place upgrade safe:
  reinstall with `allow_replace` to ship new object code, a migrated schema,
  and re-merged permissions while every existing record is preserved. Live
  records live outside the package, in `data/collections/<name>/records.tsv`
  keyed by collection, so an upgrade has no reason to touch them. (Evolving a
  schema across an upgrade — backfilling a newly added field on old rows — is
  the separate `migrations` story below, not yet implemented; adding a
  read-only/server-set field like `created_at` is safe because old rows simply
  read as empty for it.)
- `permissions` entries MERGE: each fragment file is
  `{"rules": [ ... ]}` using the same rule shape as the policy document
  (`effect`, `principal`, `actions`, optional `collection`/`object_id`,
  row filters, field lists). On install the rules are validated, stamped
  with `"package": "<package_id>"` provenance, and appended to the
  deployment policy — skipping any rule that already exists, so reinstalls
  are idempotent. This is how a site package makes its own pages public:
  ship the grant with the code instead of hand-editing policy after install.
  Invalid fragments block the whole install.
- **Deleting or changing a rule is a retirement, and an upgrade performs
  it.** Two rules are the same rule when everything but `reason` matches,
  so adding a row filter to a grant, or dropping an action from it, ships a
  NEW rule and withdraws the old one. Every install records the rules the
  package shipped (`permissions` in `data/package_baselines/<id>.json`);
  the next install removes from the policy any rule that is in that record,
  is no longer shipped, and is still tagged as this package's. Nothing to
  write: delete the rule from `rules` and it goes on upgrade.

  A box installed before 2026-11-28 has no such record, so for it (and for
  any rule you want gone whatever the box's history) list the withdrawn
  rule in the fragment's optional `retracted` array, in the same shape,
  with a `reason` that says why it was withdrawn:

  ```json
  {
    "retracted": [
      {"effect": "allow", "principal": "registered", "actions": ["read"],
       "collection": "template_runs",
       "reason": "replaced by the owner-filtered read"}
    ],
    "rules": [ ... ]
  }
  ```

  **When you delete or tighten a shipped rule, add the old rule to
  `retracted` in the same commit** and leave it there: it is how every
  older install finds out. A rule may not be in both lists (the install is
  refused). `tests/test_package_permission_retraction.py` reads this
  checkout's git history and fails, printing the entries to paste, when a
  rule that was once shipped is neither shipped nor retracted.

  Either way a live rule is removed only if it is tagged as this package's
  AND identical to the withdrawn one. A rule the operator edited no longer
  matches and a rule the operator wrote has no tag; both stay, and the
  install reports them (`permission_retractions` in the dry run and the
  install response; removed rules are kept whole in the package change
  log). `GET /permissions/unshipped` lists every rule in the policy that no
  installed package ships. See "Package Rules And Upgrades" in
  [`permissions-model.md`](permissions-model.md).
- **A grant you leave out is not a refusal for the row's owner.** With no
  rule matching, the engine's owner fallback lets whoever `owner_id`,
  `user_id` or `created_by` names read, update and delete the row. If the
  people a collection's rows belong to must not change or remove them
  (a ledger, a log, a run history, anything whose rule says "no delete"),
  ship the rule that says so:

  ```json
  {"effect": "deny", "principal": "owner_fallback",
   "actions": ["update", "delete"], "collection": "wallet_entries",
   "reason": "the ledger is the balance: entries are never edited or deleted"}
  ```

  It switches the fallback off and nothing else: your explicit grants still
  grant, admins and in-process writers are unaffected. Details and where the
  fallback reaches: "Ownership" in
  [`permissions-model.md`](permissions-model.md).
  `tests/test_owner_fallback_opt_out.py` fails until a new collection whose
  owners get update or delete from the fallback alone is either opted out,
  granted explicitly, or listed there as a deliberate decision.
- `migrations` are accepted in the manifest and reported in dry-runs, but
  install rejects them until explicit run semantics land.
- `schedules` become `task_<id>` rows in the scheduler trigger's state,
  which is where `object_daemon.process_scheduler` reads the board from.
  **If your app needs a recurring pass, declare it here.** A schedule that
  exists only in a running server's state is invisible to review, absent
  from a fresh install, and gone the next time the box is rebuilt — that
  is precisely how a demo server ended up with four nightly passes that
  appeared nowhere in this repository. Fields: `id` (becomes the state
  key, `[a-z][a-z0-9_]*`), `object_id`, `schedule`, and optional `type`
  (`cron` — the default — or `onetime`), `method` (default `POST`),
  `payload`, `description`.

  Three properties make declaring a schedule safe to do repeatedly:

  - **Run history survives.** `last_run`, `run_count` and `next_run`
    belong to the daemon and are never reset by an install. An upgrade
    that forgot when a pass last worked would make "is this actually
    running?" unanswerable.
  - **A pause is honoured.** The package declares what *should* run; an
    operator decides what *does* right now. A reinstall never restarts a
    task somebody deliberately paused.
  - **A changed expression reschedules.** Editing the cron clears
    `next_run` so the daemon recomputes it; leaving it alone keeps
    tonight's firing exactly where it was, so shipping a patch does not
    skip a run.

  Two things are refused outright, at install time rather than at 3am:
  an unparseable cron (the daemon reads that as "no next run" and moves
  on in silence — a pass that never runs and never complains), and a
  schedule aimed at an object neither this package nor the server
  provides. Removing a schedule from a manifest does **not** delete the
  task, matching the rest of install: deregistering never destroys.
- `nav` entries become rows in the `nav_entries` collection, which every
  navigation surface folds over. **If your app serves a page, declare its
  door here.** See the section below.
- `attention` entries become rows in the `attention_sources` collection,
  which the daemon's rollup pass reads its list of providers from.
  **If your app has a queue that waits on a person, declare it here.**
  See the section below.
- The HTTP install route creates a restore point first and appends changelog
  rows under `data/package_changes/{package_id}/changes.jsonl`.

## Navigation (`nav`)

A menu maintained by hand rots the moment somebody ships without editing
it, and the rot is invisible — nothing fails, the front door just
advertises a server that no longer exists. This repository had three such
lists of the same apps: the app switcher's JS array in `site_nav` (25
entries), the home page's tile grid in `site_home` (21), and a
collection-to-URL map for search hits. They disagreed with each other and
between them named none of the eight newest apps. Worse, `site_home`
existed in no package at all — it lived only on a running server, so a
rebuilt box came back with no front door and said nothing about it, which
is precisely the failure the `schedules` section was built to end for
cron.

So a door is declared by the app that owns it, and every navigation
surface becomes a fold over one registry:

```json
"nav": [
  {"id": "shop", "label": "Shop", "path": "/shop",
   "blurb": "Browse what is for sale and buy it",
   "surface": "public", "group": "Commerce", "order": 400}
]
```

- `id` becomes the `nav_entries` record id, so `[a-z][a-z0-9_]*`. It must
  be unique across every installed package: two packages writing one row
  is two packages fighting over one door.
- `label` and `path` are required. `path` starts with `/` and holds no
  whitespace.
- `blurb` is one honest line in the present tense saying what the app
  does — it is rendered under the label on the home grid. No marketing.
- `surface` is `public` | `member` | `operator` | `hidden`, default
  `member`. This governs the MENU and is not access control: permissions
  decide who may open a page, and leaving a door off the menu hides
  nothing that was not already protected. `/shop` and the public
  product/pay/portal pages are `public`; ordinary app pages are `member`;
  `/scheduler`, `/flow`, `/urls`, `/dashboard` and other admin or debug
  pages are `operator`.
- `group` is free text, default `Apps`. The house groups are **Work**,
  **Publishing**, **Money**, **Commerce**, **Warehouse** and **System**.
- `order` is an integer, default `100`. Packages band it by group (Work
  in the 0s, Publishing the 200s, Money the 300s, Commerce the 400s,
  Warehouse the 500s, System the 600s) because a group sorts where its
  earliest entry sorts — that way the reading order of the groups falls
  out of the same number, instead of a seventh list holding it.

Three properties make declaring a door safe to do repeatedly:

- **The operator's `hidden` survives.** `operator_hidden` is a separate
  boolean column and an install never writes it on an existing row. The
  package says what the app IS; the operator says what they want to SEE.
  An upgrade that silently put back a page somebody deliberately removed
  would be the same class of incident as one that restarts a paused
  nightly pass — so an operator flips `operator_hidden` (a `role:manager`
  update on `nav_entries`) instead of editing somebody else's manifest.
- **Unchanged means unwritten.** Every package-owned field — label, path,
  blurb, group, surface, order — is compared before anything is written,
  so a plan that reports `unchanged` is one where nothing at all is about
  to happen. A dry run that under-reports is worse than no dry run.
- **Removing an entry does not delete the row.** Same as the rest of
  install: deregistering never destroys.

Two things are refused, and one deliberately is not:

- A **duplicate id inside one manifest**, and an **invalid surface, path
  or order**, fail at parse time.
- A **collision with another package** blocks the install: an id already
  registered by a different package, or a path a different package
  already claims. Whichever installed last would otherwise silently win,
  and the loser's menu entry would point somewhere its own package never
  chose.
- Whether a path is actually **served** is NOT checked. Routing has three
  sources (convention, `site_routes` records, `views` records) and two of
  them are data the same install may be about to seed, so resolving a
  route here would produce false blockers. The registry records the door
  the package intends; `/urls` is where you go to see what the server
  actually answers.

If the `nav_entries` collection does not exist yet (app-nav is not
installed), nav entries are reported as `skipped` with a reason and the
install proceeds. A package must never fail because the navigation app is
absent. The corollary is an ordering note for a fresh box: **install
`app-nav` first**, or reinstall afterwards, since entries declared before
the registry exists are skipped rather than queued.

### The opt-out

`tests/test_package_nav.py` asserts that every package shipping a `site_*`
object or a `site_routes` seed declares at least one nav entry. That test
is the thing that stops the drift coming back. Some packages legitimately
serve a URL that is not a door — a mounted widget (`site_thread`,
`site_share`), a fragment inside another page
(`site_materialize_run_button`), a POST endpoint (`site_timer_actions`),
or a per-record document reached from the record itself
(`site_packing_slip`, `site_receiving_sheet`, `site_return_form`). Those
declare:

```json
"nav_optional": true
```

which makes "this app has no front page" a reviewable claim in the
manifest rather than an omission nobody notices.

## Attention (`attention`)

A menu answers "where can I go". The only question a home screen is
actually asked is **does anything need me?**, and this server is unusually
well placed to answer it, because it is built almost entirely out of gates
and derived states. Every one of them produces a queue of things a machine
deliberately refused to decide: scans sitting at `extracted` waiting to be
confirmed into expenses, time entries `submitted` waiting for an approver
who is by design not the person who logged them, invoices past their due
date, bank lines nothing matched, POs a supplier shorted, orders committed
and not yet in a box, returns that arrived and were never judged.

The system already computes all of it, on a schedule, and throws it away
at the end of each pass. `system_scan_processor` has been returning a
field literally named `needing_a_human` since the day it was written and
no surface has ever read it. The arithmetic was never missing; a place to
declare that the arithmetic *means* something was — and that declaration
can only honestly live in the package that owns the domain, because
nobody else knows that `extracted` is a waiting room and `confirmed` is
not.

So it is declared, third use of the pattern that already fixed cron
(`schedules`) and navigation (`nav`):

```json
"attention": [
  {"id": "orders_to_pick", "object_id": "system_order_attention",
   "reads": ["orders", "order_lines", "shipments", "shipment_lines"],
   "label": "Orders to pick", "path": "/orders",
   "nav_id": "orders", "group": "Commerce", "severity": "normal"}
]
```

Or, when the queue is "rows of one collection in a waiting state" (it
usually is), declare the count instead of writing a provider — see
[Declared counts](#declared-counts-collection--where):

```json
"attention": [
  {"id": "scans_to_confirm", "collection": "scans",
   "where": {"status": "extracted"},
   "detail": {"op": "count",
              "where": {"created_at": {"op": "older_than_days", "value": 7}},
              "text": "{value} over a week old"},
   "label": "Receipts to confirm", "path": "/scans",
   "nav_id": "scans", "group": "Money", "severity": "normal"}
]
```

- `id` becomes the `attention_sources` record id, so `[a-z][a-z0-9_]*`,
  and it must be unique across every installed package.
- `object_id` names the provider (below), or `collection` names the
  collection a declared count reads — exactly one of the two. Checked: a
  counter aimed at an object (or a collection) neither this package nor
  the server provides **blocks the install**, exactly as a schedule does. A counter pointing
  at nothing reads zero forever, and a queue that reads zero forever is
  indistinguishable from a queue that is empty — the silent failure this
  whole section exists to end.
- `reads` (providers only) lists the collections the provider folds its
  number from. The number is computed with no viewer, so it is shown only
  to a viewer who may read **every row** of each listed collection the box
  has — see [Who sees a provider's number](#who-sees-a-providers-number).
  Leave it out and only admins see the count.
- `label` is what a person calls the queue, in their words: "Receipts to
  confirm", not "scans.status=extracted".
- `path` is where the count clicks through to. Required, starts with `/`,
  no whitespace. **A number that cannot be acted on in one click does not
  belong on a home page.** Whether anything actually serves the path is
  not checked, for the same reason `nav` does not check it.
- `nav_id` is optional: the `nav_entries` row this count decorates, so the
  app list itself reads "Invoices — 5 overdue" with no second surface to
  maintain. Omit it when the package ships no door at all (app-intake).
- `group` is free text, default `Apps`, and uses the same house groups as
  `nav`.
- `severity` is `normal` | `warning` | `urgent`, default `normal`, and is
  the first sort key on the home band. `normal` is work waiting;
  `warning` is work that is already late (an overdue invoice); `urgent`
  is something broken (a scheduler pass that failed). Three steps,
  because a scale with more is a scale nobody calibrates.

### Declared counts (`collection` + `where`)

Ten of the first sixteen providers were the same fifteen lines: read one
collection, keep the rows in the waiting state, return `len()` and a
sentence. A declaration says that instead, and `object_attention.count`
is the one function that evaluates every declaration.

- **`where` is the permission row-filter language**, the same one a
  rule's `row_filter` uses and `object_permissions.record_matches_filter`
  decides — not a second one. Each value is a literal (`eq`), a
  `$`-variable, one `{"op", "value"}` condition (`eq`, `ne`, `in`, `gte`,
  `lte`, `gt`, `lt`), or a list of conditions ANDed. Membership is
  `{"op": "in", "value": ["unmatched", ""]}`; a bare list is refused,
  because in a row filter it is not membership. "Not one of these" is a
  list of `ne` conditions.
- **One operator is added**, for attention only: `{"op":
  "older_than_days", "value": 7}`. A `YYYY-MM-DD` value is aged in
  calendar days against the server's local date; any other value is an ISO
  datetime (`Z` accepted, naive read as UTC) aged in elapsed whole days. An
  empty or unparseable value is never older than anything. "Due before
  today" is `{"op": "older_than_days", "value": 1}` on a date.
- **Its threshold may be a setting**: `{"op": "older_than_days", "value":
  {"setting": "carrier.stuck_days", "default": 10}}` reads the first
  `app_settings` row with exactly that key and a non-blank value, once per
  count, through the key index. A value that is not a whole number of days
  ≥ 0 (`soon`, `7.5`, `-3`), or a box without app-settings, reads as the
  default. That is the only thing a declaration reads from settings: a
  number of days, by key — never an expression.
- **At least one literal equality is required** (`"status": "submitted"`,
  or `in`). The rows are fetched through the records cache's field index on
  it, so counting costs the queue, not the collection. A `where` made only
  of `ne` / ranges is refused at install.
- **"My own rows" is `$user_id`** — `{"status": "draft", "owner_id":
  "$user_id"}` — resolved for the viewer. There is no separate scope switch.

`detail` is optional: one part, or a list of parts joined with ", ".

| Part | Value |
|---|---|
| `{"op": "count", "where"?: {...}, "text": "{value} over a week old"}` | the counted rows, or those also matching `where` |
| `{"op": "sum", "field": "amount_cents", "format"?: ..., "text": ...}` | an integer field summed; an unparseable cell adds 0 |
| `{"op": "max_age_days", "field": "requested_on", "text": "oldest {value} days"}` | the oldest dated row's age; undated and future rows add nothing |

A part whose value is 0 is left out unless it says `"show_zero": true`; a
`max_age_days` with no dated rows is always left out. `{value}` is
optional: a `text` without it is a fixed sentence shown exactly when the
part would have been (`{"op": "count", "text": "failed 3 or more syncs in a
row"}`). `format` (sums only): `integer` (default), `cents` (`1,234.56`),
`dollars` (`$1234.56`), `hours` (seconds as hours, one decimal). Integer
arithmetic throughout.

**Booleans need no case-insensitive operator.** The write path stores a
`boolean` field as exactly `true` or `false` (or blank), so "enabled,
where blank means enabled" is `{"op": "in", "value": ["true", ""]}` and
"failed" is `"ok": "false"`. **"Not one of these" over an `enum`** that
must also serve as the index is the complement written out — `"status":
{"op": "in", "value": ["sent", "partial", "overdue", ""]}` — with a test
that the list plus the excluded values is the enum plus blank, so a value
added to the enum later fails a test instead of silently dropping out of
the count (`tests/test_app_invoices_package.py`).

**Counted for the viewer, through the permission engine.** A declared
count is the number of matching rows *the person looking* may read
(`object_access.Access.visible`, the same per-row question the record API
asks), and the detail is computed over the same rows. An admin sees the
whole queue; a manager whose rule grants the collection sees the rows that
rule grants; a member with an owner-filtered read sees their own; someone
with no grant sees nothing. It fails closed wherever `object_access` does:
no identity, an unreadable policy, project/share grants (not resolved).
A code provider's number, by contrast, is computed with no viewer, so it
reaches only viewers who may read every row it was folded from
([below](#who-sees-a-providers-number)) — which is why a queue that can be
declared should be: a member then sees their own share instead of nothing.

Declared counts are therefore **not rolled up**: the daemon skips them,
and removes any number a replaced provider left in `attention_counts`, a
global count being exactly what a per-viewer one must not leak. The index read is what keeps
this inside the rule below: the cost of a home render is each queue's
candidate rows, not a fold over the collection. (A collection over
`DBBASIC_RECORDS_CACHE_MAX_ROWS` has no index and is read whole, exactly as
every API list of it already is.)

Write a provider instead when the number needs another collection (a
quantity still owed across order and receipt lines), arithmetic between
fields (how far below its reorder point the worst shelf is), one field
standing in for another (a run's `started_at`, else its `created_at`), or
a comparison the row-filter language does not have (a naive local
datetime against the wall clock, in minutes). Those are loops, functions
and expressions, and configuration never gets them. The five providers
that remain, and why:

| Provider | Why it is code |
|---|---|
| `orders_to_pick` | ordered minus shipped, across orders, order lines, shipments and shipment lines |
| `pos_short_received` | the detail folds receipts and receipt lines against order lines |
| `products_to_reorder` | the detail is `reorder_point - on_hand` |
| `pickup_orders_overdue` | "not ready" has no index-able equality (it is the whole order history), `promised_at` is local wall-clock time, and the detail is in minutes |
| `scheduler_failures` | `started_at` falling back to `created_at`, distinct tasks by `task_id` falling back to `object_id`; scheduler runs are admin-read only, so gating it loses nobody |

### Who sees a provider's number

A provider's count was computed by the daemon over every row of the
collections it reads, with no viewer, and until 2026-11 it was shown to
every signed-in user — so a member with no grant on purchase orders saw how
many were short. Now `object_attention.provider_shown_to` decides, fail
closed:

- an admin sees it;
- anyone else sees it only when the entry's `reads` names at least one
  collection the box has, and for **each** of them the viewer may read
  every row, whole (`object_access.Access.reads_every_row`): no deny rule
  that applies to them (filtered or not), and either the access mode allows
  the read or some allow rule grants it with no row filter and no field
  restriction. An own-rows grant is not enough — the number is everybody's
  rows;
- an entry with no `reads`, a `reads` that does not parse, or a stored
  count whose source row is gone: admins only;
- a listed collection the box does not have holds no rows and is skipped.

`attention_counts` itself is readable by nobody but an admin: the menu
reads it in process (`action_nav_entries`), and app-nav retracts the
`registered` read rule it used to ship, so an upgraded box drops it too.

### The COUNT contract

A provider is an ordinary object exposing:

```python
def COUNT(request):
    return {"count": 3, "detail": "1 over a week old"}
```

`COUNT` and not `GET` or `POST`, deliberately: a distinct verb means the
same object stays free to answer a human on the other methods without
either use accidentally serving the other. `count` must be a real
non-negative integer — the rollup refuses to coerce a string or a float,
because every coercion here is a way for a broken provider to look like
an empty queue. `detail` is optional and is the sentence a bare number
cannot say ("62 hours awaiting approval", "18 units still owed").

A provider reads its own collections and **degrades to `{"count": 0}`
when they are absent** — a deployment that never installed your app
should not produce an error every five minutes. A provider that genuinely
fails should raise; see below for what happens then.

### Counts are a rollup, not a live fold

`object_daemon.process_attention` executes every code provider on an
interval (`DBBASIC_ATTENTION_INTERVAL_SECONDS`, default 300) and writes
the answers to the `attention_counts` collection. The home page and the
app list read that one small table.

This is not an optimisation, it is a rule. Folding a dozen collections on
every home render is how a home page becomes the slowest page, and worse:
this box went to 675MB resident and started swapping because something
folded a big collection on a timer. A home screen that folds a dozen
collections per render is that same mistake with a nicer name, and it
makes the front page's cost grow with the number of installed packages —
the one place cost must not grow. Staleness is bounded by the interval
and **stated on the page** ("as of 6 minutes ago") rather than pretended
away.

Two consequences worth knowing when you write a provider:

- **A broken provider must look broken, never look calm.** One that
  raises, or answers with a non-integer count, has its `error` written
  and its *previous* count kept, with `computed_at` left where it was.
  Zeroing it would report an empty queue when what happened is that
  nobody looked.
- **Do not do expensive work per row.** The pass runs every five minutes
  on the same box that serves requests. A full scan of your own
  collections is the intended cost; calling out to a network is not.

### Zeros disappear

A count of zero is stored (the absence of a row means the provider has
never run, which is a different fact) and **rendered nowhere**. When
every queue is empty the home page's "Needs you" band is absent entirely
— not "0 pending", not an empty panel with a heading: gone.

This is the rule that separates an inbox from a dashboard. A board that
says "0 pending approvals" every day trains people to stop reading it,
and once they have stopped they do not start again on the day it says
three. A page that is EMPTY when nothing needs them, and short when
something does, gets read every time. "Nothing needs you" is a complete
and welcome answer, and blank space gives it better than any sentence
would.

### Idempotency and the operator

The same three properties `nav` has:

- **The operator's `operator_muted` survives.** A deployment that does
  not work a queue mutes it (a `role:manager` update on
  `attention_sources`) instead of editing somebody else's manifest, and
  an install never writes that column. A muted source is not executed at
  all and its stored count is removed, so it costs nothing and shows
  nothing.
- **Unchanged means unwritten.** Every package-owned field —
  `object_id`, `collection`, `where`, `detail`, `label`, `path`, `nav_id`, `group`, `severity` — is
  compared before anything is written.
- **Removing an entry does not delete the row.** Deregistering never
  destroys.

A **collision with another package** on an `id` blocks the install: two
packages writing one row is two definitions of what needs a human, and
whichever installed last would silently win. Unlike `nav` there is no
path-collision rule — two queues legitimately point at one list, and
blocking that would be a false blocker.

If the `attention_sources` collection does not exist (app-nav is not
installed) the entries are reported as `skipped` with a reason and the
install proceeds, exactly as `nav` entries are.

## Editor Help: The DRON Schemas

Everything a package declares (schemas, manifest, permission rules) is
described by JSON Schema files in [`dron/`](../dron/), the formal side of
[DRON](dron.md). Point an editor at them and it completes keys, shows each
key's description on hover, and underlines the mistakes the server would
silently ignore (a misspelt `row_filter`, `maxlength` for
`validation.max_length`, `"surface": "private"`).

| File | Schema |
|---|---|
| `packages/*/schemas/*.json` | `dron/dron-collection.schema.json` |
| `packages/*/dbbasic-package.json` | `dron/dron-package.schema.json` |
| `packages/*/permissions/*.json` | `dron/dron-permissions.schema.json` |

**VS Code, no change to any package file.** In `.vscode/settings.json`:

```json
{
  "json.schemas": [
    {"fileMatch": ["packages/*/schemas/*.json"],
     "url": "./dron/dron-collection.schema.json"},
    {"fileMatch": ["packages/*/dbbasic-package.json"],
     "url": "./dron/dron-package.schema.json"},
    {"fileMatch": ["packages/*/permissions/*.json"],
     "url": "./dron/dron-permissions.schema.json"}
  ]
}
```

**Or per file**, a `$schema` key at the top of the file, relative to it:

```json
{"$schema": "../../../dron/dron-collection.schema.json", "name": "invoices"}
```

The loaders ignore a `$schema` key (a collection's is dropped when the schema
is normalized, the manifest's and a rules file's are never read), and the DRON
schemas allow it, so adding one never breaks an install
(`tests/test_dron_schema.py` proves it through the real loaders). The
shipped packages do not carry one: it would change every file's content hash
and restore-point baseline for no change in behaviour, so they rely on the
editor mapping above.

`tests/test_dron_schema.py` validates every shipped file against these
schemas, so a file that an editor flags is a file CI flags. A fragment that
the schema cannot judge on its own (a `required_when` naming a field the
collection does not have, two nav entries with one id) is still refused by the
loader at install; the test lists each such case.

## Authoring Workflow

1. Create the package directory and manifest.
2. Write the objects (see [`object-authoring.md`](object-authoring.md) for method shape, state, logs,
   `request["_identity"]`, and HTML form patterns).
3. Write each schema JSON (`{"fields": [{"name": "id"}, ...]}` — see the
   schemas section of [`http-api-contract.md`](http-api-contract.md) for validation and field
   permission options).
4. Seed TSV: first row is the header, tab-separated, and must include `id`.
5. Dry-run before any install:

   ```http
   GET /packages/{package_id}?dry_run=true
   Authorization: Token <token>
   ```

   The plan reports what would be created, replaced, merged, applied, or
   skipped, with warnings. Nothing is written.
6. Install (requires `DBBASIC_ENABLE_PACKAGE_INSTALLS=true` plus the admin
   gate):

   ```http
   POST /packages/{package_id}/install
   Authorization: Token <token>
   ```

7. Verify: run the objects, read the records, check
   `GET /packages/{package_id}/changes` for the install changelog, and use
   `POST /packages/{package_id}/restore` if the install needs to be rolled
   back (requires `DBBASIC_ENABLE_PACKAGE_RESTORE=true`).

## A Minimal Working Example

`packages/hello-world/` in this repository is the smallest complete package.
`packages/admin-write-probe/` is the smallest complete *app-shaped* package:
one HTML page object, one schema, one seed file, exercising records end to
end. `packages/app-projects/` and `packages/app-notes/` are the reference
*user apps*: an owner-scoped schema with `search` metadata, permission
rules granting signed-in users their own rows (`row_filter` on
`$user_id`), and a signed-in page that reads and writes records with the
visitor's session cookie. Start a new app package from `app-notes`.

`app-notes` also shows the public/private pattern: a boolean `is_public`
field plus a second permission rule (`principal: public`, `row_filter:
{"is_public": "true"}`) makes shared records readable by anyone across
every surface — pages, records API, MCP, and search — with no
visibility code in the app itself. Its permalink page (`site_note_view`)
expects a `site_routes` record mapping `/notes/{note_id:uuid}` to it;
route records are site data, so each deployment adds them next to its
other routes.

Object files inside packages are normal DBBASIC objects. A package page that
renders per-user content reads `request["_identity"]`; a package form posts to
its own object id and writes records through the object runtime. Signed-in
browser users carry their session cookie automatically.

## Rules For Generated Packages

- Never put secrets, tokens, real hostnames, or private paths in package
  content — packages are meant to be shareable source.
- Keep one package per app primitive; use `dependencies` to declare (not yet
  resolve) cross-package needs.
- Bump `version` on any content change so install changelogs and restore
  points stay meaningful.
- Prefer seed data that demonstrates the schema without pretending to be real
  data.
- Dry-run output is the review artifact: a package that cannot explain itself
  in a dry-run plan is not ready to install.
