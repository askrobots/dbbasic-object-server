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
half of the providers this replaced, and no row filter has a clock.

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
every row, project and share grants are not resolved.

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
Code providers (`object_id`) are unchanged and still rolled up by
object_daemon.process_attention.

**The detail** is the second sentence ("3 over a week old"). A part, or a
list of parts joined with ", ", each one of:

- `{"op": "count", "where"?: ..., "text": "{value} over a week old"}` --
  the counted rows, or the subset of them matching a further `where`;
- `{"op": "sum", "field": ..., "format"?: ..., "text": ...}` -- an integer
  field summed (an unparseable cell contributes 0, as every provider did);
- `{"op": "max_age_days", "field": ..., "text": ...}` -- the oldest row's
  age, from rows whose date parses and is not in the future.

A part whose value is 0 is left out unless it says `"show_zero": true`,
and a max_age part with no dated rows is always left out. `format` is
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
import object_permissions
import object_records

SOURCES_COLLECTION = "attention_sources"
COUNTS_COLLECTION = "attention_counts"

OLDER_THAN_DAYS = "older_than_days"
DETAIL_OPS = ("count", "sum", "max_age_days")
FORMATS = ("integer", "cents", "dollars", "hours")
DETAIL_LIMIT = 200
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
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
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidDeclarationError(
                f"where.{field} {OLDER_THAN_DAYS} needs a whole number of days")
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
        if not isinstance(text, str) or "{value}" not in text or len(text) > DETAIL_LIMIT:
            raise InvalidDeclarationError(f"{label}.text must be a short sentence containing {{value}}")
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


def _split_where(where: Mapping[str, Any]) -> tuple[dict[str, Any], list[tuple[str, int]]]:
    """(the row filter for record_matches_filter, the older_than_days checks)."""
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
            *, now: datetime, today: date) -> str:
    sentences = []
    for part in parts:
        subset = rows
        if part.get("where"):
            compiled = _split_where(part["where"])
            subset = [row for row in rows if _matches(row, compiled, subject, now=now, today=today)]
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

    A collection that is not installed counts zero, the posture every
    provider took (a deployment without the app has no such queue). Any
    other storage error propagates: an unreadable collection is not an
    empty queue.
    """
    now = now or datetime.now(timezone.utc)
    today = now.astimezone().date() if now.tzinfo else now.date()
    collection = declaration["collection"]
    where = declaration["where"]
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
    visible = access.visible(collection, matched)
    if not visible:
        return {"count": 0, "detail": ""}
    return {"count": len(visible),
            "detail": _detail(declaration.get("detail") or (), visible, subject, now=now, today=today)}


def _read(collection: str, base_dir: Path | str) -> list[dict[str, Any]] | None:
    try:
        return object_records.read_collection_records(collection, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return None


def rows_for(identity: Mapping[str, Any] | None, *, base_dir: Path | str,
             now: datetime | None = None) -> list[dict[str, Any]]:
    """Every attention row this viewer is shown, before sorting and zeros.

    Code providers: their stored `attention_counts` row, exactly as before.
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
    for source in sources:
        source_id = _text(source.get("id"))
        if not source_id or not _text(source.get("collection")):
            continue
        try:
            declared[source_id] = (source, declaration_from_source(source))
        except InvalidDeclarationError:
            declared[source_id] = (source, None)

    rows = [dict(row) for row in stored if _text(row.get("id")) not in declared]
    if not declared:
        return rows

    access = object_access.Access(identity, base_dir=base_dir)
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
