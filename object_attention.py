"""A declared attention count: `collection` + `where`, counted for a viewer.

An attention source (object_packages' `attention` manifest section, the
`attention_sources` registry) used to have exactly one form: an
`object_id` naming a provider with a `COUNT` method. Sixteen packages
shipped one, and ten of them were the same fifteen lines -- read one
collection, keep the rows whose status is the waiting room, return
`len()` and a sentence. This module is that fifteen lines, once, so a
package can say it instead of writing it::

    {"id": "expenses_to_approve", "label": "Expenses to approve",
     "path": "/expenses", "nav_id": "expenses", "group": "Money",
     "collection": "expenses",
     "where": {"status": "submitted"},
     "detail": {"op": "sum", "field": "amount_cents", "format": "cents",
                "text": "{value} awaiting approval"}}

**`where` is the permission row-filter language, not a new one.** Every
value is what a rule's `row_filter` accepts and
`object_permissions.record_matches_filter` decides: a literal (implicit
`eq`), a `$`-variable (`$user_id` is the viewer -- "my own rows" is
`{"owner_id": "$user_id"}`, so there is no separate `scope` switch), one
`{"op", "value"}` condition with an op from `FILTER_OPERATORS`, or a list
of such conditions ANDed. A bare JSON list is NOT membership there (it is
compared as one string), so it is refused here rather than given a second
meaning; membership is `{"op": "in", "value": [...]}`. One operator is
added, and only here: `older_than_days` (see `_age_days`), because "the
oldest of these" and "how many are over a week old" were the sentence in
half of the providers this replaced, and no row filter has a clock. Its
threshold may name an app_settings key with a default
(`{"setting": "carrier.stuck_days", "default": 10}`, `_setting_days`):
the stuck-parcel provider read its threshold that way, and a number of
days read by key is configuration, not an expression.

What the second round (invoices, parcels, mailboxes) did NOT need, and so
did not get: a case-insensitive operator (the write path stores a boolean
as exactly `true`/`false`, so `"ok": "false"` is exact), a `not_in` (a
list of `ne`, or -- where the condition must also serve the index -- the
enum's complement written out as an `in`, pinned by a test against the
schema), and a "before today" (`older_than_days` 1 on a date). What it
refused: a field that falls back to another field, a distinct count over
such a fallback, arithmetic between fields, minutes against a naive local
clock. Those stay code (docs/package-authoring.md lists the five
providers and why), and their numbers are gated, below.

**Counted for the viewer, through the permission engine.** The old
providers ran in the daemon with no identity and their numbers were shown
to every signed-in user: "Expenses to approve: 3, 1,240.00 awaiting
approval" reached a member who may read none of those expenses. A
declared count is the number of rows the VIEWER may read
(`object_access.Access.visible`, the same engine call the record API makes
per row), so an admin sees what the provider used to say, a manager the
rows a manager may read, a member their own, and someone with no grant
nothing at all. Fail closed in every direction Access already fails
closed: no identity is anonymous (no counts), an unreadable policy refuses
every row. Project and share grants count, as they do for the record API.

**And from the fields the viewer may read**, when permissions are enforced
(`object_access.enforcement_enabled`). The row decision alone let a
declaration whose `where`, sum or age named a field a rule or the schema
hides from the viewer produce a count, a total or a sentence derived from
it: "Band A tickets: 2" to someone who cannot read the band. Each row is
now judged as `Access.readable` returns it (the record API's redaction): a
condition on a field hidden in that row is false, a sum or age over one
adds nothing, and a detail part every row of which is blind is left out
(`count`, `_detail`). Off or audit-only, nothing is redacted anywhere and
the count is the row-level one; a mode that cannot be read counts nothing.
The price is one redaction per matched row (about 10 microseconds, measured
2026-12-03: a 1,000-row queue went from ~5 ms to ~14 ms for a non-admin and
from ~1.4 ms to ~11.5 ms for an admin, who used to skip the engine).

**Why counting at read time does not repeat the 675MB incident.** The
attention rollup exists because folding a dozen collections on every home
render is how a box once started swapping. A declared count does not fold
its collection: `where` must carry at least one literal equality, and the
rows are fetched through the records cache's field index
(`object_records.read_collection_records_for_plan`, the index the record
API uses for row-filtered lists), so the cost is the queue, not the
collection. The index is per cache entry and rebuilt lazily after a
write; a collection over DBBASIC_RECORDS_CACHE_MAX_ROWS has no index and
is read whole, exactly as every API list of it already is. A per-viewer
count could not be a rollup anyway without a row per viewer per queue.
Code providers (`object_id`) are still rolled up by
object_daemon.process_attention -- folding four collections per render is
the thing the rollup exists to prevent -- and so still produce one number
over everybody's rows. That number is shown only to a viewer who may read
every row of each collection the entry's `reads` names
(`provider_shown_to`), and to nobody but an admin when it names none: the
only honest way to show an aggregate is to someone the rows themselves
could reach. A per-viewer provider was rejected for the same reason the
rollup exists.

**The detail** is the second sentence ("3 over a week old"). A part, or a
list of parts joined with ", ", each one of:

- `{"op": "count", "where"?: ..., "text": "{value} over a week old"}` --
  the counted rows, or the subset of them matching a further `where`;
- `{"op": "sum", "field": ..., "format"?: ..., "text": ...}` -- an integer
  field summed (an unparseable cell contributes 0, as every provider did);
- `{"op": "max_age_days", "field": ..., "text": ...}` -- the oldest row's
  age, from rows whose date parses and is not in the future.

A part whose value is 0 is left out unless it says `"show_zero": true`,
and a max_age part with no dated rows is always left out. A `text`
without `{value}` is a fixed sentence, shown when the part would be. `format` is
`integer` (the default), `cents` ("1,234.56"), `dollars` ("$1234.56") or
`hours` (seconds as hours, one decimal) -- the formats the replaced
providers printed, kept so the sentences did not change. All integer
arithmetic: no float touches money (doctrine #10); `hours` is not money.

What was rejected: a generic "counter" object every declaration pointed at
(the daemon calls COUNT with an empty payload, so it could not have known
which queue or which viewer); counting the stored state in the daemon and
hiding it from non-admins (a manager who works the expense queue would
have lost the number); and new filter keys (`not_in`, `older_than` at the
top level) where the row-filter language already had the condition.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import object_access
import object_collections
import object_field_permissions
import object_permissions
import object_records

SOURCES_COLLECTION = "attention_sources"
COUNTS_COLLECTION = "attention_counts"

OLDER_THAN_DAYS = "older_than_days"
DETAIL_OPS = ("count", "sum", "max_age_days")
FORMATS = ("integer", "cents", "dollars", "hours")
DETAIL_LIMIT = 200
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# object_packages' attention collection pattern.
_COLLECTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# app_settings' own key pattern (its schema's validation), so a declaration
# cannot name a key no setting could ever have.
_SETTING_KEY_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
SETTINGS_COLLECTION = "app_settings"
_TRUE = ("true", "1", "yes", "on")


class InvalidDeclarationError(ValueError):
    """A `collection`/`where`/`detail` declaration that could not work."""


# --- parsing (install time, and again on every read of the registry) -------

def parse_where(where: Any, *, require_equality: bool = True) -> dict[str, Any]:
    """The `where` mapping, validated against the row-filter vocabulary.

    Raises InvalidDeclarationError naming the field. `require_equality`
    is the cost rule (module docstring): the top-level `where` of a count
    must name at least one literal `eq`/`in`, so the rows can always be
    fetched through the field index. A detail part's sub-`where` filters
    rows already fetched and does not need one.
    """
    if not isinstance(where, Mapping) or not where:
        raise InvalidDeclarationError("where must be a non-empty object")
    clean: dict[str, Any] = {}
    for field, expected in where.items():
        if not isinstance(field, str) or not _FIELD_RE.fullmatch(field):
            raise InvalidDeclarationError(f"where names an invalid field: {field!r}")
        clean[field] = _parse_conditions(field, expected)
    if require_equality and not _equality_lookups(clean):
        raise InvalidDeclarationError(
            "where needs at least one literal equality (a value, or op eq/in), "
            "so the count reads its queue through the index and not the whole collection")
    return clean


def _parse_conditions(field: str, expected: Any) -> Any:
    if isinstance(expected, str):
        return expected
    if isinstance(expected, Mapping):
        return _parse_condition(field, expected)
    if isinstance(expected, list) and expected and all(isinstance(item, Mapping) for item in expected):
        return [_parse_condition(field, item) for item in expected]
    raise InvalidDeclarationError(
        f"where.{field} must be a string, an {{op, value}} condition or a list of them "
        "(membership is {\"op\": \"in\", \"value\": [...]})")


def _parse_condition(field: str, condition: Mapping[str, Any]) -> dict[str, Any]:
    if set(condition) - {"op", "value"}:
        raise InvalidDeclarationError(f"where.{field} condition takes only op and value")
    op = str(condition.get("op") or "eq").strip().lower()
    value = condition.get("value")
    if op == OLDER_THAN_DAYS:
        if isinstance(value, Mapping):
            return {"op": op, "value": _parse_setting_value(field, value)}
        if not _whole_days(value):
            raise InvalidDeclarationError(
                f"where.{field} {OLDER_THAN_DAYS} needs a whole number of days "
                "or {\"setting\": key, \"default\": days}")
        return {"op": op, "value": value}
    if op not in object_permissions.FILTER_OPERATORS:
        raise InvalidDeclarationError(f"where.{field} has an unknown op: {op}")
    if op == "in":
        if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
            raise InvalidDeclarationError(f"where.{field} in needs a list of strings")
        return {"op": op, "value": list(value)}
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise InvalidDeclarationError(f"where.{field} {op} needs a string or number value")
    return {"op": op, "value": str(value)}


def _whole_days(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _parse_setting_value(field: str, value: Mapping[str, Any]) -> dict[str, Any]:
    """`{"setting": "carrier.stuck_days", "default": 10}`: a threshold the
    operator tunes in app_settings, with the default the package documents.

    The only thing a declaration may read from settings is a whole number
    of days, and only by naming the key: no expression, no other type."""
    if set(value) != {"setting", "default"}:
        raise InvalidDeclarationError(
            f"where.{field} {OLDER_THAN_DAYS} setting takes exactly setting and default")
    key = value.get("setting")
    if not isinstance(key, str) or not _SETTING_KEY_RE.fullmatch(key):
        raise InvalidDeclarationError(
            f"where.{field} {OLDER_THAN_DAYS} names an invalid setting key: {key!r}")
    if not _whole_days(value.get("default")):
        raise InvalidDeclarationError(
            f"where.{field} {OLDER_THAN_DAYS} setting needs a whole number of days as its default")
    return {"setting": key, "default": value["default"]}


def _iter_field_conditions(expected: Any) -> list[tuple[str, Any]]:
    items = expected if isinstance(expected, list) else [expected]
    out = []
    for item in items:
        if isinstance(item, Mapping):
            out.append((item["op"], item["value"]))
        else:
            out.append(("eq", item))
    return out


def _equality_lookups(where: Mapping[str, Any]) -> list[tuple[str, frozenset[str]]]:
    """(field, values) for every literal eq/in -- each, alone, a superset of
    the rows `where` matches, which is what makes it an index option."""
    lookups = []
    for field, expected in where.items():
        for op, value in _iter_field_conditions(expected):
            if op == "eq" and isinstance(value, str) and not value.startswith("$"):
                lookups.append((field, frozenset({value})))
            elif op == "in" and all(not item.startswith("$") for item in value):
                lookups.append((field, frozenset(value)))
    return lookups


def parse_detail(detail: Any) -> list[dict[str, Any]]:
    """The detail parts, validated. None/empty is no detail."""
    if detail in (None, "", [], {}):
        return []
    parts = detail if isinstance(detail, list) else [detail]
    clean = []
    for index, part in enumerate(parts):
        label = f"detail[{index}]"
        if not isinstance(part, Mapping):
            raise InvalidDeclarationError(f"{label} must be an object")
        unknown = set(part) - {"op", "field", "where", "format", "text", "show_zero"}
        if unknown:
            raise InvalidDeclarationError(f"{label} has unknown keys: {', '.join(sorted(unknown))}")
        op = str(part.get("op") or "")
        if op not in DETAIL_OPS:
            raise InvalidDeclarationError(f"{label}.op must be one of {', '.join(DETAIL_OPS)}")
        text = part.get("text")
        # `{value}` is optional: a part without it is a fixed sentence,
        # shown exactly when the part's value would have been ("failed 3 or
        # more syncs in a row" -- the threshold is the where, not a number
        # worth repeating).
        if not isinstance(text, str) or not text.strip() or len(text) > DETAIL_LIMIT:
            raise InvalidDeclarationError(f"{label}.text must be a short sentence")
        if text.replace("{value}", "").count("{") or text.replace("{value}", "").count("}"):
            raise InvalidDeclarationError(f"{label}.text may hold no placeholder but {{value}}")
        item: dict[str, Any] = {"op": op, "text": text}
        if op == "count":
            if "field" in part:
                raise InvalidDeclarationError(f"{label}: count takes no field")
        else:
            field = part.get("field")
            if not isinstance(field, str) or not _FIELD_RE.fullmatch(field):
                raise InvalidDeclarationError(f"{label}.field must name a field")
            item["field"] = field
        if "where" in part:
            item["where"] = parse_where(part["where"], require_equality=False)
        fmt = str(part.get("format") or "integer")
        if fmt not in FORMATS or (fmt != "integer" and op != "sum"):
            raise InvalidDeclarationError(f"{label}.format must be one of {', '.join(FORMATS)} "
                                          "(and only a sum takes a format other than integer)")
        if fmt != "integer":
            item["format"] = fmt
        show_zero = part.get("show_zero", False)
        if not isinstance(show_zero, bool):
            raise InvalidDeclarationError(f"{label}.show_zero must be true or false")
        if show_zero:
            item["show_zero"] = True
        clean.append(item)
    return clean


def canonical_json(value: Any) -> str:
    """How a declaration is stored in an attention_sources cell, and compared
    on reinstall: one spelling, so "unchanged" means unchanged."""
    if value in (None, "", [], {}):
        return ""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def declaration_from_source(source: Mapping[str, Any]) -> dict[str, Any] | None:
    """The parsed declaration of a registry row, or None for a code provider.

    Raises InvalidDeclarationError for a row whose stored JSON no longer
    parses (a hand edit): the caller decides how loudly to refuse.
    """
    collection = str(source.get("collection") or "").strip()
    if not collection:
        return None
    try:
        where = json.loads(str(source.get("where") or ""))
        detail_text = str(source.get("detail") or "")
        detail = json.loads(detail_text) if detail_text else None
    except ValueError as exc:
        raise InvalidDeclarationError(f"stored declaration is not JSON: {exc}") from exc
    return {"collection": collection, "where": parse_where(where), "detail": parse_detail(detail)}


# --- evaluation --------------------------------------------------------------

def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _age_days(value: Any, *, now: datetime, today: date) -> int | None:
    """Whole days since a stored date or datetime, or None.

    A date-only value (`YYYY-MM-DD`, the `date` field type) is aged in
    calendar days against the server's local date; anything else is parsed
    as an ISO datetime (`Z` accepted, naive read as UTC) and aged in
    elapsed whole days against UTC now. Those are exactly the two rules the
    providers this replaced used (bank lines and backorders by posting /
    request date, scans, returns and disputes by `created_at`). An empty or
    unparseable value has no age: it is never "older than", and it adds
    nothing to an oldest-age detail -- an unreadable date must not become
    evidence of anything.
    """
    text = _text(value)
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            return (today - date.fromisoformat(text)).days
        except ValueError:
            return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp).days


def _setting_days(key: str, default: int, *, base_dir: Path | str) -> int:
    """A whole-days threshold from app_settings, or `default`.

    The rule every provider that read a setting used: the first row whose
    key is exactly `key` and whose value is not blank, parsed as an integer.
    A value that is not a whole number of days (`"soon"`, `"7.5"`, `"-3"`)
    reads as the default, as does a box without app-settings: a typo in a
    setting must not turn into "every parcel is stuck" or "none ever is".
    The settings are read through the key index, not folded.
    """
    groups = (((("key", frozenset({key})),),),)
    try:
        rows, _narrowed = object_records.read_collection_records_for_plan(
            SETTINGS_COLLECTION, groups, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return default
    for row in rows:
        if row.get("key") == key and _text(row.get("value")):
            try:
                days = int(_text(row.get("value")))
            except ValueError:
                return default
            return days if days >= 0 else default
    return default


def _resolve_settings(where: Mapping[str, Any], *, base_dir: Path | str,
                      cache: dict[str, int]) -> dict[str, Any]:
    """`where` with every `{"setting", "default"}` threshold replaced by the
    number it reads now -- once per count, so every row and every detail
    part is judged against the same threshold."""
    def resolve(item):
        if (isinstance(item, Mapping) and item.get("op") == OLDER_THAN_DAYS
                and isinstance(item.get("value"), Mapping)):
            key, default = item["value"]["setting"], item["value"]["default"]
            if key not in cache:
                cache[key] = _setting_days(key, default, base_dir=base_dir)
            return {"op": OLDER_THAN_DAYS, "value": cache[key]}
        return item

    return {field: ([resolve(item) for item in expected] if isinstance(expected, list)
                    else resolve(expected))
            for field, expected in where.items()}


def _split_where(where: Mapping[str, Any]) -> tuple[dict[str, Any], list[tuple[str, int]]]:
    """(the row filter for record_matches_filter, the older_than_days checks).

    `where` has had its settings resolved (`_resolve_settings`)."""
    row_filter: dict[str, Any] = {}
    ages: list[tuple[str, int]] = []
    for field, expected in where.items():
        kept = []
        for item in (expected if isinstance(expected, list) else [expected]):
            if isinstance(item, Mapping) and item.get("op") == OLDER_THAN_DAYS:
                ages.append((field, int(item["value"])))
            else:
                kept.append(item)
        if kept:
            row_filter[field] = kept if isinstance(expected, list) and len(kept) > 1 else kept[0]
    return row_filter, ages


def _matches(row: Mapping[str, Any], compiled, subject, *, now, today) -> bool:
    row_filter, ages = compiled
    if row_filter and not object_permissions.record_matches_filter(row, row_filter, subject):
        return False
    for field, days in ages:
        age = _age_days(row.get(field), now=now, today=today)
        if age is None or age < days:
            return False
    return True


def _int(value: Any) -> int:
    try:
        return int(_text(value) or 0)
    except ValueError:
        return 0


def _format(value: int, fmt: str) -> str:
    if fmt == "cents":
        sign = "-" if value < 0 else ""
        whole, minor = divmod(abs(value), 100)
        return f"{sign}{whole:,}.{minor:02d}"
    if fmt == "dollars":
        sign = "-" if value < 0 else ""
        whole, minor = divmod(abs(value), 100)
        return f"{sign}${whole}.{minor:02d}"
    if fmt == "hours":
        return f"{value / 3600.0:.1f}"
    return str(value)


def _detail(parts: Iterable[Mapping[str, Any]], rows: list[Mapping[str, Any]], subject,
            *, now: datetime, today: date,
            hidden: list[frozenset[str]] | None = None) -> str:
    """The detail sentence over the counted rows.

    `hidden`, given when permissions are enforced, is aligned with `rows`:
    the fields of each row its viewer may not read (`rows` are then the
    readable views, without them). A row contributes to a part only when
    the viewer reads every field the part depends on in it -- the part's
    `field` and each field its `where` names -- so a hidden amount adds
    nothing to a sum, a hidden date no age, and a condition on a hidden
    field matches nothing. A part none of whose rows can contribute is left
    out even with `show_zero`: "0.00 awaiting approval" would be a claim
    about a field the viewer cannot read.
    """
    sentences = []
    for part in parts:
        subset = rows
        if hidden is not None:
            needs = set(part.get("where") or ())
            if "field" in part:
                needs.add(part["field"])
            subset = [row for row, unread in zip(rows, hidden) if not (needs & unread)]
            if rows and not subset:
                continue
        if part.get("where"):
            compiled = _split_where(part["where"])
            subset = [row for row in subset if _matches(row, compiled, subject, now=now, today=today)]
        if part["op"] == "count":
            value: int | None = len(subset)
        elif part["op"] == "sum":
            value = sum(_int(row.get(part["field"])) for row in subset)
        else:
            ages = [age for age in (_age_days(row.get(part["field"]), now=now, today=today)
                                    for row in subset) if age is not None and age >= 0]
            value = max(ages) if ages else None
        if value is None or (value == 0 and not part.get("show_zero")):
            continue
        rendered = _format(value, part.get("format", "integer"))
        sentences.append(part["text"].replace("{value}", rendered))
    return ", ".join(sentences)[:DETAIL_LIMIT]


def count(declaration: Mapping[str, Any], access: object_access.Access, *,
          base_dir: Path | str, now: datetime | None = None) -> dict[str, Any]:
    """`{"count", "detail"}` for one declaration, as `access`'s subject sees it.

    THE platform function: every declared queue is counted here and only
    here. Rows come through the field index (superset of `where`), are kept
    when `where` matches and the subject may read them, then counted.

    With permissions enforced (`object_access.enforcement_enabled`), each
    row is judged as the subject may read it (`Access.readable`, the record
    API's row decision and field redaction): a row they may not read is not
    counted, a `where` condition on a field they may not read in that row is
    false, and the detail is computed from the readable fields only
    (`_detail`). So the count is "rows where this field, which you can see,
    matches", never a number derived from a field the record API would not
    show them. With enforcement off or audit-only the record API serves
    every field, and the count is the row-level one it always was. If the
    mode cannot be determined, nothing is counted.

    A collection that is not installed counts zero, the posture every
    provider took (a deployment without the app has no such queue). Any
    other storage error propagates: an unreadable collection is not an
    empty queue.
    """
    try:
        enforcing = object_access.enforcement_enabled()
    except Exception:  # noqa: BLE001 - mode unknown: count nothing
        return {"count": 0, "detail": ""}
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date() if now.tzinfo else now.date()
    collection = declaration["collection"]
    settings: dict[str, int] = {}
    where = _resolve_settings(declaration["where"], base_dir=base_dir, cache=settings)
    parts = [{**part, "where": _resolve_settings(part["where"], base_dir=base_dir, cache=settings)}
             if part.get("where") else part
             for part in declaration.get("detail") or ()]
    lookups = _equality_lookups(where)
    groups = (tuple(((field, values),) for field, values in lookups),) if lookups else None
    try:
        rows, _narrowed = object_records.read_collection_records_for_plan(
            collection, groups, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return {"count": 0, "detail": ""}
    subject = access.subject
    compiled = _split_where(where)
    matched = [row for row in rows if _matches(row, compiled, subject, now=now, today=today)]
    if not enforcing:
        visible = access.visible(collection, matched)
        if not visible:
            return {"count": 0, "detail": ""}
        return {"count": len(visible),
                "detail": _detail(parts, visible, subject, now=now, today=today)}
    # Enforced. A row that matches as stored and whose `where` fields are all
    # readable matches as read too (the values are the same ones), so the
    # stored match above is only a cheaper first cut: the decision is the
    # readable view's.
    views: list[Mapping[str, Any]] = []
    hidden: list[frozenset[str]] = []
    for row in matched:
        view = access.readable(collection, row)
        if view is None:
            continue
        unread = frozenset(field for field in row if field not in view)
        if any(field in unread for field in where):
            continue
        views.append(view)
        hidden.append(unread)
    if not views:
        return {"count": 0, "detail": ""}
    return {"count": len(views),
            "detail": _detail(parts, views, subject, now=now, today=today, hidden=hidden)}


def parse_reads(reads: Any) -> list[str]:
    """A code provider's `reads`, validated: the collections its number is
    folded from, in the order given, without repeats. None/empty is none."""
    if reads in (None, "", []):
        return []
    if not isinstance(reads, list) or not all(
            isinstance(name, str) and _COLLECTION_RE.fullmatch(name) for name in reads):
        raise InvalidDeclarationError("reads must be a list of collection names")
    return list(dict.fromkeys(reads))


def _installed(collection: str, base_dir: Path | str) -> bool:
    return (object_records.collection_has_records(collection, base_dir=base_dir)
            or (Path(base_dir) / "schemas" / f"{collection}.json").is_file())


def provider_shown_to(access: object_access.Access, source: Mapping[str, Any] | None, *,
                      base_dir: Path | str) -> bool:
    """May this viewer be shown a code provider's stored number?

    That number was folded by the daemon with no viewer, over every row of
    the collections the provider reads, so it may only reach someone those
    rows could reach whole: every collection in the source's `reads` that
    this box has must be one the viewer reads every row of
    (`Access.reads_every_row`). Fail closed: an admin always may (they read
    everything anyway); otherwise a source with no `reads` -- a package
    from before the key, or one that never said -- a `reads` that does not
    parse, or an orphaned count with no source at all is shown to nobody
    but an admin. A collection the box does not have holds no rows, so it
    is skipped; a source all of whose collections are absent is hidden.

    "Whole" includes the schema's field permissions, which
    `reads_every_row` (rules only) does not look at. With permissions
    enforced, a listed collection whose schema could hide any field from
    this viewer in some row (`_schema_may_hide`) hides the number from them:
    the provider does not say which fields it folds, so any hidden field
    might be one it counted or described. That holds for an admin too -- the
    record API redacts a schema-hidden field for an admin like anyone else
    -- for the collections `reads` names; a source with no `reads` names
    nothing to check and stays admin-only. With enforcement off no field is
    redacted anywhere and this check is skipped; if the mode cannot be
    determined, nobody is shown the number.
    """
    try:
        enforcing = object_access.enforcement_enabled()
    except Exception:  # noqa: BLE001 - mode unknown: show nothing
        return False
    reads: list[str] | None = None
    if source is not None:
        try:
            reads = parse_reads(json.loads(_text(source.get("reads")) or "[]"))
        except (ValueError, InvalidDeclarationError):
            reads = None
    present = [name for name in reads or () if _installed(name, base_dir)]
    if enforcing and any(_schema_may_hide(access, name) for name in present):
        return False
    if access.is_admin:
        return True
    if source is None or reads is None or not access.signed_in:
        return False
    return bool(present) and all(access.reads_every_row(name) for name in present)


def _schema_may_hide(access: object_access.Access, collection: str) -> bool:
    """Could a schema field permission hide a field of ``collection`` from
    this viewer in some row (object_field_permissions.may_hide_a_field)?
    True when it cannot be ruled out, an unreadable policy included."""
    if access.policy is None:
        return True
    return object_field_permissions.may_hide_a_field(
        collection, subject=access.subject, policy=access.policy, base_dir=access.base_dir)


def _read(collection: str, base_dir: Path | str) -> list[dict[str, Any]] | None:
    try:
        return object_records.read_collection_records(collection, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return None


def rows_for(identity: Mapping[str, Any] | None, *, base_dir: Path | str,
             now: datetime | None = None) -> list[dict[str, Any]]:
    """Every attention row this viewer is shown, before sorting and zeros.

    Code providers: their stored `attention_counts` row, only to a viewer
    `provider_shown_to` allows (it used to reach every signed-in user).
    Declared sources: counted now, for this viewer (`count`), and any stored
    row for them ignored -- one written by a provider this declaration
    replaced, before the upgrade, is a global number this viewer may not be
    entitled to. A muted declared source is not counted. A declared row
    whose stored JSON no longer parses, or whose collection cannot be read,
    is left out: it is refused rather than shown as a number nobody
    computed (the daemon reports a provider's failures; a hand-broken
    declaration is visible in the registry it was broken in).

    Anonymous viewers get nothing: these are internal work queues.
    """
    if not _text((identity or {}).get("user_id")):
        return []
    sources = _read(SOURCES_COLLECTION, base_dir) or []
    stored = _read(COUNTS_COLLECTION, base_dir) or []
    now = now or datetime.now(timezone.utc)

    declared: dict[str, tuple[Mapping[str, Any], dict[str, Any] | None]] = {}
    providers: dict[str, Mapping[str, Any]] = {}
    for source in sources:
        source_id = _text(source.get("id"))
        if not source_id:
            continue
        if not _text(source.get("collection")):
            providers[source_id] = source
            continue
        try:
            declared[source_id] = (source, declaration_from_source(source))
        except InvalidDeclarationError:
            declared[source_id] = (source, None)

    access = object_access.Access(identity, base_dir=base_dir)
    rows = [dict(row) for row in stored
            if _text(row.get("id")) not in declared
            and provider_shown_to(access, providers.get(_text(row.get("id"))), base_dir=base_dir)]
    if not declared:
        return rows

    computed_at = now.isoformat()
    for source_id, (source, declaration) in declared.items():
        if declaration is None or _text(source.get("operator_muted")).lower() in _TRUE:
            continue
        try:
            answer = count(declaration, access, base_dir=base_dir, now=now)
        except (OSError, ValueError, LookupError):
            continue
        rows.append({
            "id": source_id,
            "source_id": source_id,
            "label": _text(source.get("label")),
            "path": _text(source.get("path")),
            "nav_id": _text(source.get("nav_id")),
            "group": _text(source.get("group")) or "Apps",
            "severity": _text(source.get("severity")) or "normal",
            "count": str(answer["count"]),
            "detail": answer["detail"],
            "computed_at": computed_at,
            "error": "",
        })
    return rows


# --- items the server raises itself -------------------------------------------------
#
# A box condition that needs a person and belongs to no package: a follower
# whose copy diverged from its primary (object_replication.sync_attention).
# It is a row in attention_counts with no attention_sources row, so
# provider_shown_to shows it to admins only (an orphaned count) and the
# collection's rules let no one else read it. Written only when it changes,
# so a condition that stands for a week is one item, not one per daemon pass.
# Bounded: one row per item id, removed when the condition clears.

SYSTEM_ITEM_ACTOR = "daemon:attention"
SYSTEM_ITEM_WRITTEN = "written"
SYSTEM_ITEM_UNCHANGED = "unchanged"
SYSTEM_ITEM_ABSENT = "absent"
SYSTEM_ITEM_GROUP = "System"


def put_system_item(item_id: str, *, label: str, detail: str, path: str,
                    severity: str = "urgent", base_dir: Path | str) -> str:
    """Raise (or restate) one system attention item. Returns
    SYSTEM_ITEM_WRITTEN, SYSTEM_ITEM_UNCHANGED (it already said exactly
    this) or SYSTEM_ITEM_ABSENT (no attention_counts collection here:
    app-nav not installed, so nothing could be written). Raises what the
    write raises (the caller decides; the follower's caller swallows)."""
    row = {"source_id": item_id, "label": label[:60], "path": path[:200], "nav_id": "",
           "group": SYSTEM_ITEM_GROUP, "severity": severity, "count": "1",
           "detail": detail[:200], "error": ""}
    try:
        live = object_records.get_collection_record(COUNTS_COLLECTION, item_id,
                                                    base_dir=base_dir)
    except object_records.RecordNotFoundError:
        live = None
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return SYSTEM_ITEM_ABSENT
    if live is not None and all(_text(live.get(name)) == value for name, value in row.items()):
        return SYSTEM_ITEM_UNCHANGED
    row["computed_at"] = datetime.now(timezone.utc).isoformat()
    if live is None:
        object_records.create_collection_record(COUNTS_COLLECTION, {"id": item_id, **row},
                                                base_dir=base_dir, actor=SYSTEM_ITEM_ACTOR)
    else:
        object_records.update_collection_record(COUNTS_COLLECTION, item_id, row,
                                                base_dir=base_dir, actor=SYSTEM_ITEM_ACTOR,
                                                preserve_read_only=True)
    return SYSTEM_ITEM_WRITTEN


def remove_system_item(item_id: str, *, base_dir: Path | str) -> bool:
    """Clear a system attention item. True when a row was removed."""
    try:
        object_records.get_collection_record(COUNTS_COLLECTION, item_id, base_dir=base_dir)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return False
    object_records.delete_collection_record(COUNTS_COLLECTION, item_id, base_dir=base_dir,
                                            actor=SYSTEM_ITEM_ACTOR)
    return True
