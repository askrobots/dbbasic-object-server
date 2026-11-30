# DRON: Data Rules Object Notation

**Version 0.1.** DRON is a portable description of an application's data and
the rules over it. This repository's Python server is the first engine that
reads it; the description does not mention Python, and a second engine that
reads the same files and refuses the same writes is the test of whether the
description is real.

A DRON application is a handful of JSON files:

| Part | File | Says |
|---|---|---|
| Collection | `packages/<id>/schemas/<collection>.json` | what a table of records holds, what a valid record is, which states it may move between, what freezes it, what must be unique, how it is listed and searched |
| Package | `packages/<id>/dbbasic-package.json` | which collections, rule files and seed files make up one app, what it depends on, which passes run on a clock, which doors it puts in the menu, which queues wait on a person |
| Permissions | `packages/<id>/permissions/rules.json` | who may do what to which collection or object, for which rows and fields; which earlier rules are withdrawn |

Seed data is TSV (first row the header, must include `id`); it is rows, not
rules, and has no schema of its own. Two kinds of seed row are declarations in
effect, because they are how an app's pages exist, and DRON covers them:
`seed/views.tsv` (a page: a `route`, a `layout` and a JSON list of `blocks`,
described by `dron/dron-view.schema.json`) and `seed/site_routes.tsv` (a URL
pattern pointing at an object). See
[package-authoring.md](package-authoring.md#seeded-views-and-site-routes).

DRON documents for exchange between boxes (`"dron_document": "0.1"`: a
signed JSON envelope for a purchase order, invoice, remittance and the like)
are described in [box-to-box-exchange.md](box-to-box-exchange.md); phase 0 is
built. They are data a box sends, not declarations, and have no JSON Schema
file in `dron/` yet: `object_exchange.validate_envelope` is their definition.

## What is in it, and what is not

DRON is **facts about data**. Every declaration is something you could say
aloud and a reviewer could check against a record: "an amount must be greater
than zero", "an approved entry changes only its status and notes", "a payment
cannot exceed its invoice", "only the owner moves a draft to submitted",
"scans in `extracted` wait on a person". The engine's job is to make those
true for every writer (web form, API, agent, import, the daemon), not just the
one that has a form.

It has **no loops, no functions and no expressions**. That is deliberate:
a declaration that cannot compute cannot hide a bug, can be read by a person
or a small model, and can be re-implemented by an engine in any language. When
a rule needs arithmetic across rows or another collection's state, the
declaration names code to consult and the code lives outside DRON:

- `hooks.before_write` and `locked_checks[].object` name an installed object.
  DRON says the object must be consulted, over which collections, under which
  lock, on which writes. What it decides is code.
- `schedules` name an object to call on a clock. DRON says when, not what
  happens.
- `attention[].object_id` names a provider for the few queues a count of rows
  cannot express; every queue that is rows of one collection in a waiting
  state is declared instead (`collection` + `where`).
- `objects` entries name source files.

The wiring (which route serves a page, which handler reacts to which event,
how the daemon is run) is the engine's, not DRON's.

One exception is carried in 0.1 and is flagged here so nobody mistakes it for
the pattern: a `type: computed` field may declare a `formula`, a small
arithmetic and text-join expression over the record's own fields, evaluated
by a fixed grammar (no functions, no conditions, never `eval`). Money is not
derived this way, and a broken formula stores a blank rather than failing the
write. Rollups (`sum`, `count`, `min`, `max`, `avg` over a child collection,
optional equality `where`) are declarations, not expressions.

## The row-filter language

Permission rules, transition guards and attention counts share one small
language for "which rows": `{field: test, ...}`, all tests must hold. A test
is a literal or a `$`-variable (equality), one `{"op", "value"}` condition
(`eq`, `ne`, `in`, `gte`, `lte`, `gt`, `lt`), or a list of conditions that
must all hold. The `$`-variables are a closed set: `$user_id`, `$account_id`,
`$accessible_projects`, `$owned_projects`, `$writable_projects`,
`$shared_records`, `$writable_shared_records`. Attention counts add one
operator, `older_than_days`, whose threshold may be read from a named
setting. Nothing else can be put in a filter.

## Where the definition lives

DRON is defined twice, and the two are held together by tests:

1. **The JSON Schema** (draft 2020-12), in [`dron/`](../dron/):
   `dron-collection.schema.json`, `dron-package.schema.json`,
   `dron-permissions.schema.json`, `dron-view.schema.json` (the `blocks` of a
   seeded view record), and `dron-common.schema.json` for the shared names and
   the row-filter language. Every key carries a description
   an author or a small model can act on, and the files refuse keys the
   engine would silently drop. This is what an editor reads
   ([package-authoring.md](package-authoring.md#editor-help-the-dron-schemas)).
2. **The conformance replay**, `tests/test_platform_differential.py` (run
   deliberately with `pytest -m conformance`): one long scripted session of
   requests, errors and changes to what is on disk, played against two trees
   and compared response for response. Today it compares this engine against
   an earlier commit of itself, which is how caches are proven never stale.
   It is also the shape a second engine would be held to: install the same
   packages, replay the same session, give the same answers.

`tests/test_dron_schema.py` is the stitching (it runs with the standard
library alone: it carries its own small JSON Schema validator, so no
`jsonschema` package is needed, and it is the way to catch a misspelt key in a
package of your own: `python -m pytest tests/test_dron_schema.py -k <package>`).
It validates every shipped schema, manifest and rules file, every seeded view's
`blocks` and every seeded site route against the JSON Schema or the checks
beside it, and for a list of
declarations it checks that the loader and the schema give the same verdict.
Where they differ the difference is written down in that file, with which side
is right and why, so a new disagreement fails the build. The schema cannot
express a few cross-field facts (a `required_when` that names a field the
collection lacks, a duplicate nav id, bounds that leave no value, a declared
count with no literal equality); the loader refuses those at load and the test
lists them.

The JSON Schema says what is well formed. The replay says what the engine
does with it. Neither alone is the definition.

## Versioning

This is DRON 0.1: the first machine-readable form, written from what the
Python loaders accept and the shipped packages use. It will change, and
a change to what a declaration means is named on this page.
Each schema file says "DRON 0.1" in its description; raise it, and this page,
in the same commit as any change to the files in `dron/`.

## Known gaps in 0.1

Where the Python loaders are laxer than the schema, the schema is the intended
definition and the loader is the thing to tighten (none was changed while this
was written). The main ones, each pinned in `tests/test_dron_schema.py`:

- Unknown keys are dropped without a word (collection root, field, manifest
  sections and entries, permission rules). A misspelt `row_filter` in a rule
  drops the filter and widens the rule. A misspelt manifest section ships
  nothing and installs cleanly; `docs/package-authoring.md` says so now, and
  names this test as the way to catch it.
- Permission rules accept any action, any principal and any operator at load;
  a typo is a rule that never applies, or (an unknown operator) a request that
  fails later. `$userid` is read as a literal that never matches.
- Values are coerced where they should be refused: `required: "no"` is true,
  `nav_optional: "no"` is true, a string `version` is truncated, a boolean
  row-filter value never matches because stored booleans are `"true"`.
- Synonyms the engine honours but DRON does not define: `regex`, `readonly`,
  `readOnly`, a `computed` flag, `validation.required`, `validation.choices`,
  `validation.in`, an `{"values": [...]}` enum, capitalised types and
  effects.
- Two shipped files carry a key that does nothing: `denominations.json` says
  `maxlength` (the limit is `validation.max_length`) and `unit_prices.json`
  has a root `label`. They are listed in the test and left as they are,
  because correcting the first would start enforcing a length.
- Not described yet: the deployment policy document (`access_mode`, `roles`,
  `user_roles`), and the shape of object source files. (Seeded view and route
  records are described; the view blocks by `dron-view.schema.json`, the route
  and view columns by checks in `tests/test_dron_schema.py`.) The loader does
  not check a seeded view's `blocks` at install: a bad block draws a
  placeholder card at runtime, which is why the schema refuses what the
  renderer only tolerates.
