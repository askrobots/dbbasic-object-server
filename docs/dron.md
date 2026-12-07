# DRON: Data Rules Object Notation

**Version 0.3.** DRON is a portable description of an application's data and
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
built. They are data a box sends, not declarations. `dron/dron-document.schema.json`
describes the envelope and the body of each document kind as far as
`object_exchange.validate_envelope` checks them; the engine stays the
authority, and what needs computation is the engine's alone (see "Known gaps
in 0.3").

## What is in it, and what is not

DRON is **facts about data**. Every declaration is something you could say
aloud and a reviewer could check against a record: "an amount must be greater
than zero", "an approved entry changes only its status and notes", "a payment
cannot exceed its invoice", "only the owner moves a draft to submitted",
"scans in `extracted` wait on a person". The engine's job is to make those
true for every writer (web form, API, agent, import, the daemon), not just the
one that has a form.

It has **no loops, no functions and no expressions** (one exception, below). That is deliberate:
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
by a fixed grammar (two functions, `round` and `floor`, no conditions, never
`eval`), written out with a conformance table under "Formula grammar" below.
Money is not derived this way, and a broken formula stores a blank rather than
failing the write. Rollups (`sum`, `count`, `min`, `max`, `avg` over a child collection,
optional equality `where`) are declarations, not expressions.

## Formula grammar

A `type: computed` field may carry a `formula`. This section is the whole
language, as the engine (`object_computed.py`) reads it today, written so a
second engine (a browser one, say) can be held to it. The table at the end is
the contract: `tests/test_formula_conformance.py` reads it out of this file
and runs every row through the real evaluator, so the two cannot drift.
Where today's behaviour looks like a mistake it is described as it is and
listed under "Known quirks". The limits (see "Limits") were added after this
section was first written, because writing it found that one field value could
stall a write for a minute and that three host errors failed the write instead
of storing a blank.

A formula is a small expression over the record's **own** fields: numbers,
text, field names, `+ - * /`, parentheses, unary minus and two functions,
`round` and `floor`. It has no conditions, no comparison operators, no booleans
and no way to reach another record (a rollup does that, below). It is read by a
hand-written recursive-descent parser and is never handed to `eval`.

```ebnf
formula  = expr ;
expr     = term , { ( "+" | "-" ) , term } ;          (* left to right *)
term     = factor , { ( "*" | "/" ) , factor } ;      (* left to right *)
factor   = number | string | call | field
         | "(" , expr , ")" | "-" , factor ;          (* unary minus binds tightest *)
call     = ( "round" | "floor" ) , "(" , expr , { "," , expr } , ")" ;
number   = ( digit | "." , digit ) , { digit | "." } ;
string   = '"' , { any character but '"' } , '"' ;
field    = ( letter | "_" ) , { letter | digit | "_" } ;
(* white space between tokens is skipped; letter and digit are any
   Unicode letter and digit (Python str.isalpha, isdigit) *)
```

`call` is only a call when the name is exactly `round` or `floor` (lower case)
and the next token is `(`. Any other name followed by `(` parses as a field
followed by a stray `(` and is a broken formula. A bare `round` is a field
named `round`. The arity (`round` one or two arguments, `floor` one) is
checked after the arguments are read, not by the grammar.

**Precedence, highest first:** unary `-`; `*` and `/`; `+` and `-`. All binary
operators associate to the left. There is no unary `+`.

### Values

A value is **text** or a **number**. A number is a whole number (exact, up to
1001 digits) or a decimal (a fraction, never a binary float). Every number is
zero or between 1e-1000 and 1e1001 in size (see "Limits").

- A string literal is text. It runs to the next `"`; there are no escapes, so
  a string cannot contain `"`, and a backslash is a backslash. `'x'` is not a
  string.
- A number literal is digits with an optional `.`; there is no exponent, sign
  or `_` in a literal (a leading `-` is the operator). `1.50` is 1.5 and `007`
  is 7. A literal past the limits for reading a number (more than 100
  significant digits, or a fraction below 1e-1000) is a broken formula
  (`Number out of range`), not text: the formula's author wrote it.
- A field reference takes the record's text for that field. A field the record
  does not have reads as the empty string. `true`, `false` and `null` are not
  keywords; they are field names, and blank.
- **Reading text as a number.** Where an operator wants a number, a text is
  read as one when, after trimming white space, it is a whole number or a
  decimal Python's `Decimal` accepts (`1_000` and `1e3` included, `NaN`,
  `Infinity`, `0x10`, `1,5` and the empty string excluded) **and** that is
  within the limits: at most 2048 characters before trimming, at most 100
  significant digits, and zero or at least 1e-1000 and below 1e1001 in size (written
  `1e1000` is a number, `1e1001` and `1e-1001` are not). A text past the limits
  is text, exactly like `abc`: `+` joins it and `- * /` are a broken formula.
  A text that is a whole number or a decimal with no fraction (`2.0`) is a
  **whole** number.
- A date or a time is text. `2026-12-06 + 1` is `2026-12-061`.

### Operators

| Operator | Number and number | Anything else |
| --- | --- | --- |
| `+` | the sum | **if either side does not read as a number**, both are written as text and joined (the empty string joins as nothing) |
| `-` `*` `/` | the result | a broken formula |
| unary `-` | the negation | a broken formula |

`+` decides per pair, left to right: `1 + 2 + t` is `3` then `3t`, and
`t + 1 + 2` is `t1` then `t12`. Blank (a missing or empty field) is text, so
`blank + 1` is `1` but `blank * 1` is broken: only `+` falls back to joining.
There are no comparison operators; `<`, `==` and the like are an unexpected
character. There is no way to compare a number with a text.

### Division, whole-number formulas and rounding

Whole numbers add, subtract and multiply exactly up to 1001 digits (a wei
balance is fine); a result of 1e1001 or more, or a fraction below 1e-1000, is a
broken formula (`Number out of range`). `/` divides as a decimal to 60 digits.
After that:

- A formula whose literals and fields are **all whole numbers** (a literal such
  as `1.0` counts as whole) is an *integer formula*: its final value, if it is
  not whole, is rounded **half away from zero** once, at the very end, so
  `7 / 2 * 2` is `7` and `7 / 2` is `4`, `-7 / 2` is `-4`, `1234 * 825 / 10000`
  (101.805) is `102`. Only the end result is rounded, never an intermediate
  division. This is Python's `ROUND_HALF_UP` (ties go away from zero), not the
  banker's rounding of Python's built-in `round()` (which would give 2 for 2.5).
- A formula with any **fractional** literal or field value keeps its fraction:
  `f / 2` with f `1.5` is `0.75`. A formula is judged fractional by its
  leaves (literals and field values), not by an intermediate result.
- A result prints without trailing zeros and never with an exponent
  (`0.000000001 * 0.000000001` is `0.000000000000000001`), except that a text
  join prints a number with Python's `str` (quirk 2). A decimal result is
  held to 28 significant digits (quirk 5), except what `round(x, n)` returns,
  which prints exactly as rounded.
- Division by zero (`/ 0`, `/ 0.0`, `/ field` that is 0 or reads as 0) is a
  broken formula.

### Functions

| Call | Meaning |
| --- | --- |
| `round(x)` | `x` to a whole number, half away from zero: `round(2.5)` is 3, `round(-2.5)` is -3 |
| `round(x, n)` | `x` to `n` places, half away from zero, on the exact decimal: `round(1.005, 2)` is `1.01`. The result is a decimal by request and prints without trailing zeros. `n` must read as a whole number of 0 or more; when `x` already has no more than `n` places it is returned as it is (`round(2.5, 30)` is `2.5`). The result prints exactly as rounded, every digit, not cut to the 28 digits of other decimal results: `round(x, 18)` on an 18-decimal coin amount keeps all 18 places. Arithmetic on it (`round(x, 2) + 1`) is ordinary arithmetic again, at 28 digits (quirk 5) |
| `floor(x)` | `x` to a whole number toward minus infinity: `floor(-2.5)` is -3 |

`x` is any expression that reads as a number (a text such as `"2.5"` or a field
holding `2.5` does). A text that does not is a broken formula. Because the
arguments are read first, `round()` with no argument is reported as an
unexpected `)`, not as an arity error. A function call is a whole number
result or, for `round(x, n)` with `n` above 0, a decimal. Neither function is
affected by the integer-formula rounding above.

### When a formula runs, and what a broken one does

- A formula is recomputed on every write of its own record (create, update,
  the backfill helper) and stored as text, so lists, filters, sort and search
  see it. A rollup on the same record is recomputed first, so a formula may
  read it. A client cannot write a computed field.
- Formulas run in the order the fields are declared, and each reads the record
  as it stands at that point: an earlier formula that reads a later computed
  field sees that field's previous stored value, and a formula that names its
  own field sees its previous value.
- A **broken formula stores the empty string and the write succeeds**. Broken
  means the evaluator raised `FormulaError`: an unexpected character,
  unterminated string, unexpected or missing token, missing `)`, leftover
  tokens, a non-number where a number is required, division by zero, a bad
  `round`/`floor` call, a number out of range, a text join over the limit, a
  formula over the length or nesting limit. The table gives each message.
  Any other error the host language raises while evaluating (an
  `Exception`, not an interrupt) is turned into `FormulaError` too, so no
  formula can fail the write. The one exception is running out of memory
  (`MemoryError`): that is the machine's state, not the formula's, and the
  write fails rather than hiding it as a blank. Messages are for tests and logs; the stored
  value is just blank. When a formula is broken twice over, a syntax error is
  reported before an evaluation error, because the whole formula is parsed
  before any of it runs.
- A `formula` that is empty or only white space, or not a string, is not a
  formula: the field is left as it is.
- A broken formula is **not** told apart from a formula whose answer is the
  empty string (`""`): both store a blank.

### What is refused when the schema is saved

A package's schema (install and update) is held to DRON:

- `formula` on a field whose `type` is not `computed`: `field 'note': formula
  is only evaluated on a field with "type": "computed", and this one is type
  'integer'` (or `type 'text' (the default)` when no type is written).
- `formula` and `rollup` on the same field: `has both a formula and a
  rollup; a computed field has one or the other (the formula's result would
  replace the rollup's)`.
- A formula that does not parse, over a limit included: `field 't': formula
  '1 +' does not run: Unexpected token: None`. Every formula a shipped package
  declares parses (`tests/test_formula_bounds.py` checks them all).

Every save (the schema API, and every other write of a schema file, a package
install included) refuses a formula on a computed field that is over the
length or nesting limit: `widgets: field 't': formula refused: Formula is 1001
characters long; the most is 1000`, or `... Formula nests parentheses more
than 50 deep`. A save through the schema API does **not** parse the formula:
a schema already on a box may hold one that does not, and it keeps storing a
blank rather than blocking the save (or a package update merged with the
operator's copy). Reading a stored schema checks nothing here, so a box never
stops reading its own file over a formula.

A formula that names a field that does not exist, or is not a string, is
**accepted**, and stores a blank (or is skipped) on every write. The JSON
Schema in `dron/` says a formula is a non-blank string; the loader does not
check it.

### Limits

A formula is evaluated during the write, in the request (the HTTP server
does not hand the write to a thread), so its cost is a limit on the whole
server, not only on that write. The limits make every formula finish in well
under a millisecond or two on ordinary hardware, whatever the record holds:

| Limit | Value | Over it |
| --- | --- | --- |
| Formula length | 1000 characters | broken (blank); refused at save |
| Nesting of parentheses (a group or a call) | 50 deep | broken (blank); refused at save |
| A run of unary `-` | no limit (it does not nest) | |
| Reading a text as a number | 2048 characters, 100 significant digits, zero or at least 1e-1000 and below 1e1001 | the text is text |
| A number literal | 100 significant digits, zero or at least 1e-1000 | broken (`Number out of range`) |
| A number the formula makes | zero or 1e-1000 up to (not including) 1e1001 | broken (`Number out of range`) |
| A text a `+` join makes | 100000 characters | broken (`Text result longer than 100000 characters`) |

Why these: 100 digits is three times a wei balance (about 30 digits) and far
beyond any amount or quantity; 1e1000 is far beyond any physical or monetary
size, and keeps every whole number under the host's 4300-digit limit for
printing one, with room for one multiplication. 1000 characters is fourteen
times the longest shipped formula. 50 levels is more than any readable
formula and far inside the host's recursion limit. The join ceiling keeps a
computed text well below the 16 MiB a stored field may hold.

Arithmetic runs in its own decimal context (28 significant digits, as Python's
default gives, and division at 60), so a caller's settings cannot change a
result. Nothing else changed: the 28-digit decimal result (quirk 5) and the
60-digit division are as they were.

### Rollups and the grammar

A rollup does not use this grammar. It is a declaration (`collection`,
`fk_field`, `op`, `field`, optional equality `where`), evaluated by
`compute_rollup` in the same module. It shares two things with formulas: how a
text is read as a number (above) and how a number is written. Its rules:

- `where` keeps the child rows whose field, as text, equals the value, as text.
- `count` is the number of rows kept, whether or not `field` holds a number.
- The others read `field` of each kept row as a number and **skip the ones that
  do not read as one** (blank, text). `sum` of nothing is `0`; `min`, `max` and
  `avg` of nothing are the empty string.
- A child value is read as a number with a formula's limits, so a value past
  them (`1e1000000`, a 101-digit number) is skipped like any other text.
- `avg` divides to 60 digits and prints all of them (a formula's decimal stops
  at 28); the average of 1, 2, 2 is `1.666...67`. It is not rounded to a whole
  number, however whole the inputs.
- Nothing a rollup does can break: no error is expected, and if the host
  raises one anyway the rollup stores the empty string rather than failing
  the child's write (running out of memory excepted, as for formulas).
- A child write computes each of the parent's rollups once; the parent's own
  update then uses those values (its formulas see them) rather than reading
  the children again.

Rollup conformance (the rollup `where` is shown only when a row uses it; the
child rows are the collection's rows after the `fk_field` match):

<!-- rollup-conformance:start -->
| rollup | children | result | note |
| --- | --- | --- | --- |
| `{"op": "sum", "field": "v"}` | `[{"v": "1.5"}, {"v": "2"}, {"v": "x"}, {"v": ""}]` | `"3.5"` | text and blank children are skipped |
| `{"op": "sum", "field": "v"}` | `[]` | `"0"` | sum of nothing is 0 |
| `{"op": "count"}` | `[{"v": "x"}, {"v": ""}]` | `"2"` | count ignores field |
| `{"op": "avg", "field": "v"}` | `[{"v": "1"}, {"v": "2"}]` | `"1.5"` |  |
| `{"op": "avg", "field": "v"}` | `[{"v": "1"}, {"v": "2"}, {"v": "2"}]` | `"1.66666666666666666666666666666666666666666666666666666666667"` | 60 digits, not rounded |
| `{"op": "avg", "field": "v"}` | `[{"v": "x"}]` | `""` | no number to average |
| `{"op": "min", "field": "v"}` | `[{"v": "3"}, {"v": "-1.5"}]` | `"-1.5"` |  |
| `{"op": "max", "field": "v"}` | `[]` | `""` | min, max of nothing are blank |
| `{"op": "sum", "field": "v", "where": {"s": "paid"}}` | `[{"v": "1", "s": "paid"}, {"v": "2", "s": "open"}]` | `"1"` | where compares as text |
| `{"op": "count", "where": {"s": 1}}` | `[{"s": "1.0"}, {"s": "1"}]` | `"1"` | 1.0 and 1 differ as text |
| `{"op": "sum", "field": "v"}` | `[{"v": "1e1000000"}, {"v": "2"}]` | `"2"` | a value past the limits is text, skipped |
<!-- rollup-conformance:end -->

### Conformance table

Each row is a formula, the record it runs against (every value is text), and
what a conforming engine stores. A result in backticks is a JSON string; the
stored value is that string. `ERROR` is a broken formula: the engine must
refuse it (store a blank); the last column then gives the message the
reference engine raises, which a second engine does not have to match
word for word. The table is parsed by the test; keep each row on one line and
do not use `|` in a cell.

<!-- formula-conformance:start -->
| formula | row | result | note |
| --- | --- | --- | --- |
| **Literals** | | | |
| `1 + 2` | `{}` | `"3"` | integers add |
| `007` | `{}` | `"7"` | leading zeros are dropped |
| `1.50` | `{}` | `"1.5"` | a fraction prints without trailing zeros |
| `.5 + .5` | `{}` | `"1"` | a literal may start with a dot |
| `1.0 + 1` | `{}` | `"2"` | 1.0 is a whole number |
| `"x" + "y"` | `{}` | `"xy"` | strings join |
| `""` | `{}` | `""` | an empty string is a value, not an error |
| `"a\n"` | `{}` | `"a\\n"` | no escapes: the backslash stays |
| `'x'` | `{}` | `ERROR` | `Unexpected character in formula: "'"` |
| `1e3` | `{}` | `ERROR` | `Trailing tokens in formula` |
| `1.2.3` | `{}` | `"None"` | quirk 1: a malformed number is not an error |
| `true` | `{}` | `""` | no boolean or null literals; this is a field named true |
| **Field references** | | | |
| `name` | `{"name": "Ada"}` | `"Ada"` | a field's text |
| `missing` | `{}` | `""` | an absent field is blank |
| `missing + 1` | `{}` | `"1"` | blank in + is the empty string or 0 |
| `missing * 2` | `{}` | `ERROR` | `Non-numeric operand for '*'` |
| `x` | `{"x": " 7 "}` | `" 7 "` | a bare field keeps its text as it is |
| `x + 1` | `{"x": " 7 "}` | `"8"` | numbers are read after trimming |
| `x + 1` | `{"x": "1e3"}` | `"1001"` | a field value may carry an exponent |
| `x + 1` | `{"x": "1_000"}` | `"1001"` | and underscores |
| `x + 1` | `{"x": "9007199254740993"}` | `"9007199254740994"` | integers are exact above 2**53 |
| `d + 1` | `{"d": "2026-12-06"}` | `"2026-12-061"` | a date is text: joined, not added |
| **Operators and precedence** | | | |
| `2 + 3 * 4` | `{}` | `"14"` | * before + |
| `(2 + 3) * 4` | `{}` | `"20"` | parentheses |
| `10 - 4 - 3` | `{}` | `"3"` | left to right |
| `-a` | `{"a": "6"}` | `"-6"` | unary minus |
| `--a` | `{"a": "6"}` | `"6"` | twice |
| `-a / 4` | `{"a": "6"}` | `"-2"` | unary binds tighter than / |
| `-t` | `{"t": "hello"}` | `ERROR` | `Cannot negate a non-number` |
| `+1` | `{}` | `ERROR` | `Unexpected token: '+'` |
| `t - 1` | `{"t": "hello"}` | `ERROR` | `Non-numeric operand for '-'` |
| `t + 1 + 2` | `{"t": "hello"}` | `"hello12"` | once text, always text, left to right |
| `1 + 2 + t` | `{"t": "hello"}` | `"3hello"` | 1 + 2 adds first |
| `a + b` | `{"a": "1.5", "b": "2.5"}` | `"4"` | decimals add; 4.0 prints as 4 |
| `0.1 + 0.2` | `{}` | `"0.3"` | decimal, never binary float |
| **Division and rounding of whole-number formulas** | | | |
| `7 / 2` | `{}` | `"4"` | the one result is rounded half away from zero |
| `-7 / 2` | `{}` | `"-4"` | so -3.5 is -4 |
| `1 / 3` | `{}` | `"0"` |  |
| `1234 * 825 / 10000` | `{}` | `"102"` | 101.805 is stored as 102 |
| `7 / 2 * 2` | `{}` | `"7"` | rounded once at the end: 7, not 8 |
| `1 / 3 + 1 / 3 + 1 / 3` | `{}` | `"1"` | 1, not 0 |
| `1.0 / 3` | `{}` | `"0"` | 1.0 is whole, so this is an integer formula |
| `f / 2` | `{"f": "1.5"}` | `"0.75"` | a fractional operand keeps the fraction |
| `f / 3` | `{"f": "1.5"}` | `"0.5"` |  |
| `0.1 / 3` | `{}` | `"0.03333333333333333333333333333"` | 28 significant digits |
| `a / z` | `{"a": "6", "z": "0"}` | `ERROR` | `Division by zero` |
| **round** | | | |
| `round(2.5)` | `{}` | `"3"` | half away from zero, not banker's |
| `round(-2.5)` | `{}` | `"-3"` |  |
| `round(0.5)` | `{}` | `"1"` |  |
| `round(7 / 2)` | `{}` | `"4"` | 7 / 2 is 3.5 inside round |
| `round(1.005, 2)` | `{}` | `"1.01"` | exact decimal: 1.01 (binary float gives 1.0) |
| `round(-2.555, 2)` | `{}` | `"-2.56"` |  |
| `round(5, 2)` | `{}` | `"5"` | trailing zeros are not printed |
| `round(1 / 3, 5)` | `{}` | `"0.33333"` |  |
| `round("2.5")` | `{}` | `"3"` | numeric-looking text |
| `round(round(2.5) + 0.4)` | `{}` | `"3"` | nests |
| `round(1, 2, 3)` | `{}` | `ERROR` | `round() takes one or two arguments` |
| `round()` | `{}` | `ERROR` | `Unexpected token: ')'` |
| `round(1, -1)` | `{}` | `ERROR` | `round()'s places is a whole number, 0 or more` |
| `round(t)` | `{"t": "hello"}` | `ERROR` | `Non-numeric argument to round()` |
| `round(123456789012.123456789012345678, 18)` | `{}` | `"123456789012.123456789012345678"` | what round returns prints exactly: 30 digits, not 28 |
| `round(1234567890123456789012345678.99, 2)` | `{}` | `"1234567890123456789012345678.99"` | the cents are kept |
| `round(1234567890123456789012345678.995, 2)` | `{}` | `"1234567890123456789012345679"` | rounded once, half away from zero |
| `round(x, 18)` | `{"x": "123456789012.1234567890123456789"}` | `"123456789012.123456789012345679"` | an 18-decimal coin amount, rounded to its 18 places |
| `-round(x, 18)` | `{"x": "123456789012.123456789012345678"}` | `"-123456789012.123456789012345678"` | negation keeps it exact |
| `round(x, 2) + 1` | `{"x": "1234567890123456789012345678.99"}` | `"1234567890123456789012345680"` | quirk 5: arithmetic on it is at 28 digits again |
| **floor** | | | |
| `floor(2.5)` | `{}` | `"2"` |  |
| `floor(-2.5)` | `{}` | `"-3"` | toward minus infinity |
| `floor(-7 / 2)` | `{}` | `"-4"` | -3.5 is -4 |
| `floor(n)` | `{"n": "9007199254740993"}` | `"9007199254740993"` | exact |
| `floor(1, 2)` | `{}` | `ERROR` | `floor() takes one argument` |
| **Names, calls and syntax** | | | |
| `Floor(2.5)` | `{}` | `ERROR` | `Trailing tokens in formula` |
| `round (2.5)` | `{}` | `"3"` | space before ( is fine |
| `foo(1)` | `{}` | `ERROR` | `Trailing tokens in formula` |
| `round + 1` | `{}` | `"1"` | round alone is a field |
| `(1` | `{}` | `ERROR` | `Missing closing parenthesis` |
| `1 +` | `{}` | `ERROR` | `Unexpected token: None` |
| `1 2` | `{}` | `ERROR` | `Trailing tokens in formula` |
| `"abc` | `{}` | `ERROR` | `Unterminated string literal` |
| `1 < 2` | `{}` | `ERROR` | `Unexpected character in formula: '<'` |
| `a == b` | `{"a": "1", "b": "1"}` | `ERROR` | `Unexpected character in formula: '='` |
| **Size and precision** | | | |
| `99999999999999999999 * 99999999999999999999` | `{}` | `"9999999999999999999800000000000000000001"` | whole numbers are exact (up to 1001 digits) |
| `0.000000001 * 0.000000001` | `{}` | `"0.000000000000000001"` | never in exponent form |
| `0.0000001 + "x"` | `{}` | `"1E-7x"` | quirk 2: text joins print a small fraction as an exponent |
| `"s" + 2.5 * 100` | `{}` | `"s250"` | quirk 2: a whole result joins as a whole number |
| `round(0.5, 5) + ""` | `{}` | `"0.5"` | quirk 2: no trailing zeros, as the stored number |
| `round(x, 2) + " EUR"` | `{"x": "1.5"}` | `"1.5 EUR"` | a join cannot pad the cents |
| `x * -1 + "a"` | `{"x": "0.0"}` | `"0a"` | no negative zero |
| `7 / 2 + "x"` | `{}` | `"3.5x"` | quirk 3: a join does not round |
| **Limits** | | | |
| `x + 1` | `{"x": "1e1000000"}` | `"1e10000001"` | past the limits a value is text, so + joins it |
| `x * 2` | `{"x": "1e1000000"}` | `ERROR` | `Non-numeric operand for '*'` |
| `x + 1` | `{"x": "1e1001"}` | `"1e10011"` | 9e1000 still reads as a number, 1e1001 does not |
| `x + 1` | `{"x": "1e-1001"}` | `"1e-10011"` | and 1e-1000 the smallest fraction |
| `x * x` | `{"x": "1e600"}` | `ERROR` | `Number out of range` |
| `x * x` | `{"x": "1e-600"}` | `ERROR` | `Number out of range` |
| `round(2.5, 30)` | `{}` | `"2.5"` | nothing to round: returned as it is |
| `round(x, 1000)` | `{"x": "0.125"}` | `"0.125"` |  |
| `-----1` | `{}` | `"-1"` | a run of unary minus is counted, not nested |
<!-- formula-conformance:end -->

### Known quirks

Found while writing this section. They are documented as they behave, not
fixed, and `tests/test_formula_conformance.py` pins each one, so fixing one
means changing this list on purpose. (Three found then are fixed: host errors
that failed the write, a field value that took a minute to read, and the JSON
Schema's stale description. See "Limits" and "What is refused when the schema
is saved".)

1. **A malformed number is not an error.** `1.2.3`, `1..2` and a digit such
   as `²` pass the tokenizer and read as nothing: alone or in a `+` join it
   becomes the text `None` (`1..2 + 1` is `None1`); in `- * /` it is a broken
   formula.
2. **A text join prints a number its own way.** A number joined to text is
   written with Python's `str` of the value as computed: a whole result as a
   whole number (`"s" + 2.5 * 100` is `s250`, and zero is never `-0`), a
   fraction without trailing zeros (`round(0.5, 5) + ""` is `0.5`, so a join
   cannot pad cents: `round(1.5, 2) + " EUR"` is `1.5 EUR`), and a small
   fraction in exponent form (`0.0000001 + "x"` is `1E-7x`, though
   `0.0000001 + 0` is `0.0000001`). Before the limits a join could show
   trailing zeros by accident of which operator made the number (`s250.0`,
   `0.50000`, but `round(5, 2) + ""` was `5`); it now agrees with how the
   stored number prints, apart from the exponent.
3. **A join does not round an integer formula.** `7 / 2 + "x"` is `3.5x`; the
   half-away rounding only happens when the final value is a number.
4. **An unknown field is blank, silently.** A mistyped field name stores a
   blank, or a `+` that joins nothing, with no error at save or at write.
   `+` and `* - /` treat blank differently (see Operators).
5. **A decimal result is held to 28 significant digits** (the precision of
   Python's default context, which the evaluator's own context keeps), though
   division itself works to 60: `0.1 / 3` is
   `0.03333333333333333333333333333`. A whole-number division of integers of
   more than 60 digits loses its low digits to zeros. A rollup `avg` keeps 60.
   What `round(x, n)` returns is printed exactly, but `+ - * /` on it, or on
   any decimal of more than 28 digits, rounds to 28 (half to even) without a
   word: `round(x, 2) + 1` with x `1234567890123456789012345678.99` is
   `1234567890123456789012345680`.
6. **`1.0` is a whole number.** `1.0 / 3` is an integer formula and gives `0`;
   `1.5 / 3` gives `0.5`.
7. **Computed fields see stale values.** Declaration order matters (see "When a
   formula runs").
8. **Money.** The text above says money is not derived by formula; the
   shipped invoice and payment packages derive cents balances with whole-number
   `+ - *` formulas, which is exact (no float, no rounding unless a `/` is
   present).
9. **A whole number written with more than 100 digits is text.** A formula can
   make a whole number of up to 1001 digits, but stored and read back by
   another formula (or a rollup) one of more than 100 digits is text, not a
   number.

## The row-filter language

Permission rules, transition guards and attention counts share one small
language for "which rows": `{field: test, ...}`, all tests must hold. A test
is a literal or a `$`-variable (equality), one `{"op", "value"}` condition
(`eq`, `ne`, `in`, `gte`, `lte`, `gt`, `lt`), or a list of conditions that
must all hold. The `$`-variables are a closed set: `$user_id`, `$account_id`,
`$accessible_projects`, `$owned_projects`, `$writable_projects`,
`$shared_records`, `$writable_shared_records`. Attention counts add one
operator, `older_than_days`, whose threshold may be read from a named
setting. Nothing else can be put in a filter. A transition guard's
`principal` is not part of this language: it names who, in the permission
rules' principal grammar, beside the guard's `when`.

## Regular expressions

A declaration holds a regular expression in one place: a field's
`validation.pattern`. It is written in a small dialect that Python's `re` and
ECMAScript (the engine behind JSON Schema validators and browsers) read
alike, and DRON, not the engine underneath, says what it means. The `pattern`
keywords inside the files in `dron/` are written in the same dialect.

**The whole value must match.** A pattern is not searched for: `[a-z]+`
refuses `abc1`. The anchors `^` and `$` are therefore optional, and fine to
keep for the reader. An ECMAScript engine gets the same answer from
`new RegExp("^(?:" + pattern + ")$", "u")`; the `u` flag (whole characters,
not UTF-16 halves) is the one JSON Schema names. A JSON Schema `pattern`
keyword is a search, so a pattern copied into one keeps its meaning only with
its anchors written.

What a pattern may hold:

| Form | Meaning |
|---|---|
| a character | itself. The characters `^ $ \ . * + ? ( ) [ ] { } \|` are written with a backslash when meant literally; `/` may be |
| `.` | any one character except a line end: line feed, carriage return, U+2028, U+2029 |
| `[abc]`, `[a-z0-9_]`, `[^...]` | one character from the set, with ranges; `^` first means "any but these" |
| `\d`, `\D` | an ASCII digit `0`-`9`; anything else |
| `\w`, `\W` | an ASCII letter, digit or `_`; anything else |
| `\s`, `\S` | white space as ECMAScript lists it (tab, line feed, vertical tab, form feed, carriage return, space, no-break space, U+1680, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F, U+3000, U+FEFF); anything else |
| `\t \n \r \f \v` | tab, line feed, carriage return, form feed, vertical tab |
| `\xHH`, `\uHHHH` | the character with that code, two or four hexadecimal digits (not half of a surrogate pair: write a character above U+FFFF as itself) |
| `^`, `$` | the start and the end of the value, and nothing else |
| `(...)`, `(?:...)` | a group |
| `(?=...)`, `(?!...)` | a lookahead: what follows does, or does not, match |
| `a\|b` | either |
| `*`, `+`, `?`, `{n}`, `{n,}`, `{n,m}` | repetition; a `?` after one makes it lazy, which never changes whether a whole value matches |

Inside a class: `\d \D \w \W \s` and the character escapes work; a literal
`]`, `[`, `\` or `^` (first) is written with a backslash; a literal `-` is
written first, last or as `\-`.

Everything else is refused, because the two engines read it differently or
only one reads it: lookbehind (`(?<=`, `(?<!`), named groups, inline flags
(`(?i)`; write `[Aa]`; the scoped form `(?i:...)` is refused too, although
ECMAScript 2025 engines such as Node 24 accept it, since older ones do not),
backreferences (`\1`, `\k`), possessive quantifiers
(`a++`) and atomic groups, conditionals and comments, `\b` and `\B`, `\A`,
`\Z` and `\z` (write `^` and `$`), Unicode properties (`\p{...}`), `\0`,
control and named characters, the long form `\u{...}`, a count written
`{,m}`, an unescaped `{`, `}` or `]` meant literally, a backslash before a
character that needs none (`\-` outside a class, `\@`), a repeated anchor or
lookahead, an empty class (`[]`, `[^]`) or one that starts with `]`, a class
inside a class (`[[:alpha:]]`), `&&`, `||` and `~~` inside a class, a range
that starts or ends with `\d`, `\w` or `\s`, and `\S` inside a class (write
`[^\s]`, or `\S` outside).

Four meanings are fixed here because the engines' own defaults differ:

- **`$` is the end of the value.** Python's `$` also matches just before a
  final line feed, so in Python `a$\n` matches an `a` followed by a line feed
  and in ECMAScript nothing matches it. The engine reads `$` as the end only. The other way to close the difference, refusing every
  value that holds a line feed, was not taken: a `textarea` value has line
  feeds by right, and a pattern such as `[^x]*` is entitled to admit them.
- **`\d` and `\w` are ASCII.** Python's default counts every Unicode digit
  and letter (`\d` matched the Arabic-Indic digits), ECMAScript's does not.
- **`\s` is ECMAScript's list.** Python's default adds U+001C to U+001F and
  U+0085 and leaves out U+FEFF; Python's ASCII-only reading leaves out the
  no-break space and the rest. Neither is what a browser does, so the engine
  spells the list out.
- **`.` stops at four line ends**, not only at the line feed as in Python.

A package that declares a pattern outside the dialect is refused when it is
installed or upgraded, and in a dry run, with the file, the field, the pattern
and what to write instead:

```
schemas/widgets.json: widgets: field 'code' validation: pattern '(?i)[a-z]+' is not a DRON regular expression: an inline flag ((?i at position 0) is not in the dialect; write both cases, as in [Aa]. The dialect is in docs/dron.md, "Regular expressions"
```

A schema already on a box (an operator's own, or one saved through the schema
API) is not refused. If its pattern is in the dialect it has the meaning
above; if not, it is matched with Python's `re` as it always was, and nothing
reports it (see "Known gaps in 0.3").

`tests/test_dron_regex.py` holds the table of patterns with the verdict for
each, and compares the engine with ECMAScript on every allowed pattern (the
table's and every shipped one) against a list of values chosen for the
differences above. ECMAScript's answers are recorded in
`tests/dron_regex_ecmascript.json`, written by Node from the same cases
(`tests/dron_regex_reference.js`); where `node` is installed the test runs it
again and compares.

## Where the definition lives

DRON is defined twice, and the two are held together by tests:

1. **The JSON Schema** (draft 2020-12), in [`dron/`](../dron/):
   `dron-collection.schema.json`, `dron-package.schema.json`,
   `dron-permissions.schema.json`, `dron-view.schema.json` (the `blocks` of a
   seeded view record), `dron-policy.schema.json` (the deployment's own
   permission policy, `data/permissions/policy.json`), `dron-document.schema.json`
   (the signed envelope boxes send each other), and
   `dron-common.schema.json` for the shared names and the row-filter language. Every key carries a description
   an author or a small model can act on, and the files refuse keys the
   engine would silently drop. This is what an editor reads
   ([package-authoring.md](package-authoring.md#editor-help-the-dron-schemas)).
2. **The conformance replay**, `tests/test_platform_differential.py` (run
   deliberately with `pytest -m conformance`): one long scripted session of
   requests, errors and changes to what is on disk, played against two trees
   and compared response for response. Today it compares this engine and its
   packages against an earlier commit of both (or, for a change to the engine
   alone, the earlier engine with today's packages), which is how caches are
   proven never stale and how a change meant for one kind of rule is proven
   to change nothing for policies without it.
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
[dron-write-semantics.md](dron-write-semantics.md) writes out what the engine
does with one create, update or delete: the order of every check that can
refuse it, which refusal wins, and what each refusal answers, every statement
pinned by a test.

## Versioning

This is DRON 0.3. A version is `MAJOR.MINOR`, and the two parts promise
different things:

- **A minor version only adds**: a key, a choice, an operator or a
  `$`-variable that no earlier declaration could have used. A package written
  for an earlier minor of the same major means the same under the new one. An
  engine that reads minor N installs a package written for any minor up to N
  of its major, and refuses one written for a later minor, which may say
  something it would drop or misread.
- **A major version changes or removes** what something already in the
  language means. An engine refuses a package written for another major,
  older or newer: the same file could mean something else.

A package names the version it was written for in its manifest,
`"dron": "0.3"` (`dron/dron-package.schema.json`; the scaffold,
`scripts/new_package.py`, writes it). The check is made when a package is
installed or upgraded, and in a dry run, before anything is written: a value
that is not `"MAJOR.MINOR"` text, another major, or a later minor than the
server reads is refused with a message naming the version the package asks
for and the version the server reads. A manifest without the key was written
before versions were declared and installs as it always did; every package
shipped here is one today. Only a package being installed is checked: what a
box already holds (installed schemas, its policy, its records) is read as it
is, whatever version it was written under. The version of an exchange
envelope (`dron_document`) is that format's own and is not this one.

0.1 was the first machine-readable form, written from what the Python loaders
accept and the shipped packages use. 0.2 adds the manifest's `dron` key and
tightens one place where the schema was looser than the engine: in a field's
`permissions`, a list of principals is allowed only under the keys `edit`,
`read` and `hidden` (the engine reads a list nowhere else and raised at the
first request that touched the field). 0.2 has not been released, so this is
part of it and the version was not raised again. Nothing in 0.1 or in a shipped
package used a list under any other key. 0.2 also gives `validation.pattern` a
dialect ("Regular expressions"): 0.1 said only "a regular expression", the
engine read it as Python's `re` does, and a package could declare a pattern a
second engine reads differently or not at all. Such a pattern is refused at
install now. Every pattern in a shipped package was already in the dialect, so
none was changed. For a pattern in the dialect the meaning moved in four
places, all at the edge: `$` no longer matches before a final line feed (seen
only in a pattern that goes on past the `$` or holds it in a lookahead, since
the whole value must match), `\d` and `\w` are ASCII, `.` no longer matches a carriage
return, U+2028 or U+2029, and `\s` is ECMAScript's list (U+001C to U+001F
and U+0085 are no longer white space, U+FEFF is). Three shipped patterns use
`\s` or `\S` (the link URL in app-links, the mail address in app-mail-sync,
`matched_to` in app-banking) and none uses `\d`, `\w` or `.`, so those three
fields now take a value holding one of the five control characters and refuse
one holding U+FEFF; nothing else a shipped package accepts or refuses changed. 0.2 also adds the collection key
`additional_fields` (`"allow"`, the default and what every schema meant before
the key existed, or `"refuse"`: a write naming a field the schema does not
declare is refused); no shipped schema uses it. 0.2 also adds two field rules,
neither used by a shipped schema: `validation.min` / `max` on a `date`,
`datetime` or `timestamp` field are days (`"2026-01-31"`, `today`, `today+N`,
`today-N`; before, any bound on such a field refused every write of it), and
the field key `set_on_create` (true lets whoever creates the record send a
field its `permissions` make `read` for them, in that create only). The deployment policy and the exchange
envelope have schemas (`dron/dron-policy.schema.json`,
`dron/dron-document.schema.json`; description only: no engine behaviour
changed). Likewise, the manifest values listed
under "Known gaps in 0.3" as refused at install (a null section, an attention
`severity` or where-operator of the wrong kind, and so on) were read as absent
or as a default before; they are refused now, and no shipped manifest used
one. The engine's version is `object_packages.DRON_VERSION`. Each
schema file says "DRON 0.3" in its description; raise it there, in
`DRON_VERSION`, in the scaffold and on this page in the same commit as any
change to the files in `dron/`, and say here what the change means.

0.3 adds to the deployment policy the key `combining`, how its rules combine
(owner decision A1). `legacy`, or leaving the key out, means what every
policy written before 0.3 meant. `dron-1` is the other value: field lists
combine by union over every allow rule that grants the action, a field any of
them names in `denied_fields` stays withheld, a create or update decision's
lists also bound the keys the write sends, a schema field's level is `hidden`
if any matching entry says so, else the highest (owner decisions A3, A4), and
there is no implicit owner fallback (A5): an owner gets only what a rule
grants, which is what an `owner` rule is for (under `dron-1` it also names
the owner of a `u_<id>_...` object), and the `owner_fallback` opt-out has
nothing left to switch off. Until A5 was built a save naming `dron-1` was
refused and a stored file naming it could not be read; both work now. A save
that changes the key is held until the operator confirms a report of what
owners lose, per collection and action, measured on the box's rows
([http-api-contract.md](http-api-contract.md), "Permissions Policy"), and a
restore whose policy changes it in either direction reports it as a
loosening that needs confirming, with the same losses. Any other value is
refused at save, and a stored file naming one cannot be read (503). The full
statement, with the cases the decisions left open and the 18 owner writes A5
decided, is in [permissions-model.md](permissions-model.md), "`dron-1`: field
lists and field levels" and "`dron-1`: no implicit owner fallback". A box
that never names `dron-1` decides nothing differently. The policy schema's
`combining` enum gains `dron-1` without raising the DRON version: 0.3
introduced the key and reserved the value, and a server that does not decide
it refuses the policy (fails closed) rather than misreading it.

0.3 also adds a third rule effect, `require` (owner decision A2): a row the
rule's principal reaches must match its `row_filter`, whatever allows the row,
and a field the row lacks or holds blank never matches. It grants nothing and
only an admin role bypasses it ([permissions-model.md](permissions-model.md),
"Require rules"). A require must have a non-empty `row_filter` and a
`collection`, and may not have `object_id`, `fields`, `denied_fields`,
`on_behalf` or the `owner_fallback` principal. It applies under every
`combining` mode. No rule shipped here uses it, so every existing policy
decides exactly as before. A package that ships a require rule (or retracts
one) must declare `"dron": "0.3"` or later: the install is refused otherwise,
because a server that reads only 0.2 would refuse such a package for its
unknown effect, a message that reads like a typo, where the declared version
gives it the real reason ("written for DRON 0.3 ... upgrade the server").
A package declaring 0.2 or 0.1, or nothing, installs as before.
A require condition on a `$`-variable that resolves to nothing for the
subject holds for no row, and a stored require with a mistake the save would
refuse is read strictly (it refuses more, never less); both are described in
permissions-model.md. Where a require does not reach (rollup and
materialized totals, some package objects' reads) is listed there too, under
"Require rules and reads".

0.3 also lets a transition guard name a `principal` (owner decision A6):
`{"to": "approved", "principal": "role:manager", "when": {"lvl": "low"}}`
allows the move only when the caller is the principal AND every `when` pair
holds on the stored row. The principal is written as a permission rule's is
(`public`, `registered`, `owner`, `role:<name>`, `user:<id>`,
`account:<id>`, `subscription:<plan>`; not `owner_fallback`) and is read by
the same parser, so an unknown one is refused at save and install with the
rules' message. It is a guard, not a grant: `owner` is the stored row's
owner keys with no fallback under either combining mode, an admin role
matches only a guard that names it, and an anonymous caller matches only
`public`. A move listed more than once where any of its entries names a
principal is refused, because whether several guards on one move mean "any"
or "all" is not decided; a move listed twice with no principal means what it
always did. A principal holds no white space or control character. A create
through the record API is judged as the move from the field's default, for
anyone but the admin token (known issue 13 in dron-write-semantics.md). A state field whose map carries a guard must say where a row starts: a `default`, or a `""` key listing the allowed starts; without either the schema is refused at save and install. **A package object's write is not asked the
guards unless it passes the caller's subject** (`**access.transition_guards()`):
the key binds the record API and objects that opt in, not every writer. Saving
or installing a schema whose principal-guarded field package objects write
without opting in names those objects in a warning (a static scan; refuses
nothing), and the governance view lists them. Writers that are not asked guards
(storage writers, imports, replication) are listed in
[permissions-model.md](permissions-model.md), "Transition guards that name a
principal". The version stays 0.3, for the
reason 0.2 took its later additions without a bump: 0.3 has not been released
(no tag carries `DRON_VERSION`), so this is part of it. That differs from
`dron-1` in `combining` (A5), which stayed at 0.3 because 0.3 had introduced
the key and reserved the value; here the key itself is new, and what keeps it
within 0.3 is that 0.3 is unreleased. Once 0.3 is released, a new guard key
like this one is a minor bump (0.4). A package whose schema names a guard
principal must declare `"dron": "0.3"` or later, as a package shipping a
require must, so a server that cannot read the key refuses the package by its
version rather than by an "unexpected key" that reads like a typo. No shipped
schema names one, so nothing installed decides differently.

## Known gaps in 0.3

Where the Python loaders are laxer than the schema, the schema is the intended
definition and the loader is the thing to tighten.

The package loader now refuses, at install and before anything is written,
what the schema refuses in these classes, naming the file, the entry or rule,
the key and the DRON spelling: unknown keys (collection root, field,
validation, the closed objects, manifest sections and entries, permission
rules and their files); unknown actions, principals, operators and
`$`-variables in rules and transition guards; values of the wrong type that
used to be coerced (`required: "no"`, `nav_optional: "no"`, a text or
fractional `version`, a boolean row-filter value, a text capability); the
synonyms the engine honours but DRON does not define (`regex`, `readonly`,
`readOnly`, a `computed` flag, `validation.required`, `.not_null`,
`.choices`, `.in`, a `{"values": [...]}` enum, capitalised types, effects,
schedule types, methods and nav surfaces) and unknown field types. No shipped
file used a synonym. The two shipped dead keys (`denominations.json`'s
`maxlength`, `unit_prices.json`'s root `label`) were removed, not converted:
`validation.max_length` would have started enforcing a length.

The same install-time refusal covers the value checks that only the schema
used to make, each of which was refused later (at a write, a request or a
render) or silently never applied:

- validation: `min`, `max`, `exclusive_min` and `exclusive_max` that are not a
  number (or text the numeric-bound pattern reads, so not `"1_0"`); on a
  `date`, `datetime` or `timestamp` field, a `min` or `max` that is not a day
  (`"2026-01-31"`) or `today`, `today+N`, `today-N`, and such a bound on any
  other field;
  `min_length` and `max_length` that are not a whole number of at least 0;
  a `pattern` that is not text, does not compile or is outside the dialect
  in "Regular expressions";
- fields: a permission level that is not `edit`, `read` or `hidden`; a list of
  principals under any key but `edit`, `read` and `hidden`; a relation with no
  collection, or one that is not a collection name, or a `display_field` that
  is not a field name; a `formula` or a `rollup` on a field that is not
  `type: computed`, or both on one field; a rollup with no `collection`,
  `fk_field` or `op`, an `op` that is not `sum`, `count`, `min`, `max` or
  `avg`, an op other than `count` with no `field`, a `collection`, `fk_field` or
  `field` that is not a name, a `where` that is not an object of field name to
  one scalar; a `label`, `help`, `placeholder` or `description` that is not
  text; a `default` that is not a scalar or null; `ui`, `layout` or
  `validation` that is not an object; an `enum` that is empty, holds a
  non-scalar or repeats a value; a `visible_when` with no `field` (or
  `equals` not text, `in` not a list of text); a `store` other than `extra`;
- the collection: `name`, `collection`, `title`, `description` that are not
  text (a blank or null name fell back to the file's); `hooks`, `views`,
  `search`, `capabilities` (a list is refused), `blocks`, `forms`, `ui` and
  the other sections that are not objects (`"hooks": "hook_x"` declared no
  hook); `hooks.before_write` that is not an object id; `views.list_mode` that
  is not one of `table`, `board`, `tree`, `calendar`, `cards` or `feed`;
  `search.fields`, `search.result_fields`, `views.list_fields`,
  `detail_fields`, `filter_fields`, `blocks.feed.summary_fields` and a form's
  `fields` that are not lists of field names (`search.fields` at least one);
  `views.board`, `tree`, `calendar` and `blocks.feed` that are not objects, a
  `views.related` entry without a collection name and an `fk_field`, a
  `blocks.feed` without `owner_field` and `time_field`; a `message` of a
  `unique` or `locked_when` entry that is not text.

The manifest is held to the same rule: a `null` for `attention`, `nav`,
`objects`, `schemas`, `seed`, `permissions`, `schedules`, `connectors`,
`dependencies`, `migrations`, `description` or `compatibility` (leave the key
out); a `compatibility` value that is not text; a `schedules[].description`,
`nav` `blurb` or `group`, or `attention` `group` that is not text; a `nav`
`order` that is not a whole number, or a `nav` `surface`, `attention`
`nav_id`, `severity` or `connectors[].entry` that is blank, not text or not
spelt as DRON spells it; an `attention` `reads` that is not a list; an
`attention` `detail` that is null, blank or empty, a detail `format` or `op`
that is not one of the allowed texts; and a where-operator that is missing,
not text or not spelt as DRON spells it (`GT` for `gt`), in a count's `where`
or a detail part's `where`. A manifest refusal stops the dry run with the same
text instead of listing it in `warnings` (the manifest is read before any plan
is made). Mutating every shipped manifest finds no value the schema refuses
and the loader accepts.

The refusal names the file, the field or entry, the key and the allowed values,
and the package dry run reports it in `warnings` with the same reason. No
shipped package used any of them, so none was changed. `SCHEMA_STRICTER` in
`tests/test_dron_schema.py`, the list of declarations the schema refuses and
the loader accepted, is empty: a new entry is a disagreement to fix.

What is still open:

- **A stored pattern outside the regular-expression dialect is not
  reported.** A package is refused for one ("Regular expressions"). A schema
  already on a box, or saved through the schema API, is read as before: a
  pattern in the dialect gets the dialect's meaning, one outside it is matched
  with Python's `re`, and no finding says which fields those are (the policy
  has a findings report; schemas have none yet).
- **The dialect does not bound the time a pattern takes.** `(a*)*b` is in it,
  and both engines backtrack on it. A package's patterns are its author's;
  nothing limits the nesting of repetition.
- **A browser's `pattern` attribute is stricter than the dialect.** It
  compiles with ECMAScript's `v` flag, which wants `( ) { } / |` escaped
  inside a class. The dialect is the `u` flag's, the one JSON Schema names;
  the server does not write the attribute.
- **The engine's own name checks still use Python's `$`.** A field name,
  package id or the like that ends in a line feed passes the engine's check
  (`re.match` with `$`) and is refused by the schema, whose patterns are read
  with the dialect's `$`. No test case holds one. Field patterns are not
  affected.
- The engine still honours the synonyms, and the loose values, in a schema
  already stored on a box (an operator's own, or one saved through the schema
  API) and in the deployment's own policy file: a box must not stop reading its
  own data over a key. A package declaration is held to DRON, and so is a
  policy an operator saves (next item).
- The deployment policy document is described by `dron-policy.schema.json`
  (`access_mode`, `roles`, `user_roles`, `admin_roles`, `rules`; each rule is
  the rule definition of `dron-permissions.schema.json`, reused). The engine's
  reading of a stored policy (`object_permissions.policy_from_dict`) is laxer
  in ways that matter: an unknown key is ignored, so a misspelt rule key is
  dropped and **a misspelt `row_filter` turns an allow into a rule covering
  every row**, and a deny with an unknown principal, a `$`-variable that is not
  one or an `expires_at` that is not a date is silently never applied. The
  cases are listed in `tests/test_dron_schema.py` (`POLICY_ENGINE_LAXER`),
  with which side is right. Two moments are treated differently:
  - **Saving is held to DRON.** `PUT /permissions/policy` (and
    `object_permission_store.replace_policy`, which installs the starter
    policy) refuses, before anything is written, a policy with an unknown key
    on the policy or on a rule (with the closest spelling), an unknown effect,
    action, principal form, row-filter operator or `$`-variable, a value of the
    wrong type the engine would coerce, or a `valid_from`/`expires_at` that
    does not parse: `400`, naming each rule by index and package tag, and the
    key. It reuses the package check (`check_rule_declaration`). Rules the
    stored policy already holds, read the same way by the engine, are not
    judged again, so `GET /permissions/policy` then `PUT` it back saves, on a
    box carrying package rules from an older release too. The exception fails
    closed: while the stored file has a serious finding, a save that would
    write the affected rule back in its widened form (making a typo
    "written" and erasing its report) is refused, naming the finding, until
    the same save fixes or removes it. All 13 `POLICY_ENGINE_LAXER` cases are
    refused at save.
  - **Reading is reported, not refused.** A policy file written by hand or
    left by an older release loads exactly as before and every decision is
    the same. Each mistake is reported, with what the engine does with it
    today and how to fix it: an `/admin/status` alert, `policy.findings` and
    warnings in `/permissions/status`, `findings` in `/permissions/unshipped`,
    a startup log line while permission checks are on, and `findings` in a
    restore's policy-difference preview. The ones that make the policy allow
    more than written (an ignored key that narrows an allow, a deny that can
    never apply, an ignored `rules` or `admin_roles`) are marked `serious`.
    Beside them are non-serious **warnings** (`kind: "warning"`, also in the
    `PUT /permissions/policy` answer as `warnings`): a create/update/delete
    allow for `registered` or `public` with no `row_filter`, a rule naming a
    collection or role that does not exist (with a did-you-mean), an exact
    duplicate rule. They never refuse a save, raise an alert or change a
    decision (docs/permissions-model.md).
    A package install, which rewrites the file, writes a rule or a
    misspelt top-level key (`rulez`, `admin_role`) with a serious finding
    back as the file held it, so the finding is not lost and no decision
    changes.
  - **An allow that is wider than written can be switched off.** With
    `DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS` on, every stored allow rule
    with a serious finding (a narrowing key that is ignored or null) grants
    nothing: decisions are made as if it were absent, while it stays in the
    file to be fixed. The finding says "this rule is not applied"; with the
    setting off it says "this rule applies more widely than written; set
    DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS to stop applying it". The
    setting is off by default, so an existing box decides as it did on
    upgrade; the default may turn on in a later release
    (docs/permissions-model.md).
  - **Still the owner's decision:** the deny side. A stored deny that never
    applies (a principal that matches nobody, an expiry that does not parse,
    a filter that matches no row) also lets the policy allow more than
    written, and whether it should fail closed when read is not decided. The
    setting above does not touch deny rules: each is applied, or not, exactly
    as before, and reported.
- The exchange envelope is described by `dron-document.schema.json`: the
  envelope's keys and each document kind's body (purchase order, order
  confirmation, invoice, credit note, remittance, receipt, and the control
  messages). Every refusal `validate_envelope` makes that a schema can express
  is made by the schema too, and the 219 envelopes the exchange tests build
  and validate were checked against it (every one the engine accepted, the
  schema accepts). Engine only, because they need computation: the signature
  and the canonical bytes (sorted keys, no floats, ASCII keys), the SHA-256 a
  delivery or a refusal names, the clock window, a remittance whose settled
  amounts add up to `paid_minor`, two lines with one `line_id`, a
  `created_at` that is not a real day, and that a float is never a number
  here (JSON Schema's integer includes `1850.0`). Where the schema is
  stricter than the engine it is right (a quantity `"1_0"` that Python reads
  as 10, a `unit_code` that is a number, the documented optional keys
  `charge_minor`, `payment_reference`, `quantity_rejected` and refusal `code`
  with the wrong type); the cases are `ENVELOPE_*` in
  `tests/test_dron_schema.py`. The patterns end in `$`, which Python's `re`
  also lets match before a final newline (so the engine accepts an id ending
  in a newline); a validator that follows ECMAScript refuses it, as this
  test's validator now does (it reads the files' patterns in the dialect of
  "Regular expressions"), and that is the intended reading. The long proposal
  printed in section 3 of box-to-box-exchange.md is marked illustrative and is
  refused by both. The envelope's own version (`dron_document: "0.1"`) is not
  DRON's.
- Not described yet: the shape of object source files. (Seeded view and route
  records are described; the view blocks by `dron-view.schema.json`, the route
  and view columns by checks in `tests/test_dron_schema.py`.) The loader does
  not check a seeded view's `blocks` at install: a bad block draws a
  placeholder card at runtime, which is why the schema refuses what the
  renderer only tolerates.
