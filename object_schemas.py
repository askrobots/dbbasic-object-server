"""Schema metadata for DBBASIC collections.

Schemas describe the fields, validation hints, and relations Scroll can use to
render forms, tables, and diagrams. They are metadata, not the default storage
engine; objects can still read/write TSV files, APIs, SQL, or other backends.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping

import object_collections
import object_computed
import object_permissions
from object_versions import DEFAULT_DATA_DIR

SCHEMAS_DIR = "schemas"
_FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

# Storage engine opt-in (docs/append-only-storage-design.md). A schema's
# top-level "storage" key selects how object_records.py physically writes
# a collection's records.tsv: "classic" (default, omitted key) rewrites the
# whole file per write, unchanged from the original behavior; "append"
# opts a collection into append-only writes with last-wins-by-id reads.
# Only present in the normalized schema when the source payload set it, so
# a schema that never mentions storage stays byte-identical to before this
# feature existed (see the metadata-key handling in _normalize_schema).
STORAGE_CLASSIC = "classic"
STORAGE_APPEND = "append"
VALID_STORAGE_MODES = frozenset({STORAGE_CLASSIC, STORAGE_APPEND})
# What a write may do with a field the schema does not declare. "allow" (the
# default, and what every schema meant before the key existed): it is stored
# unchecked, as a new column. "refuse": the write is refused (object_records).
ADDITIONAL_FIELDS_ALLOW = "allow"
ADDITIONAL_FIELDS_REFUSE = "refuse"
ADDITIONAL_FIELDS_MODES = (ADDITIONAL_FIELDS_ALLOW, ADDITIONAL_FIELDS_REFUSE)

# Module-level cache for parsed+normalized manual schemas.
#
#   key    (base_dir exactly as the caller spelled it, schema name)
#   value  (schema file path, stat signature, normalized schema)
#
# A HIT IS ONE DICT LOOKUP AND ONE lstat(). It used to be four
# Path.resolve() calls and three stats (71 us), because the path-safety
# check ran before the cache was consulted, on a name the cache had already
# validated; get_schema is called 50 times per list and 120-340 times per
# write, so that check was a third to a half of those requests. The check is
# not skipped, it is made unnecessary: an entry is only stored for a schema
# file that passed it AND is a regular file, and the signature is taken with
# lstat, so a schema file later replaced by a symlink (the one way the path
# could start pointing outside the schemas directory) no longer matches and
# goes back through _schema_path.
#
# INVALIDATION IS BY WHAT IS ON DISK. The server may be several workers,
# and the daemon, the package installer, the schema API in another worker
# and an operator's editor all write these files; nothing tells this
# process. Every call stats the file and compares
# (mtime_ns, ctime_ns, size, inode, device):
#   - an in-place edit moves mtime (and ctime, which unlike mtime cannot be
#     set back by a restore or `touch -r`);
#   - an atomic replace (replace_schema, the installer) is a new inode even
#     when it lands in the same timestamp tick with the same size, which
#     the (mtime_ns, size) signature this replaces could not tell apart;
#   - device and inode also cover a relative base_dir after a chdir.
# The stat is taken BEFORE the file is read, so a write landing mid-read
# leaves a signature older than the content and the next call re-reads. A
# file changed within _SCHEMA_CACHE_RACY_NS of being read is not cached at
# all: a second in-place write inside the filesystem's timestamp
# granularity would leave the same stat behind (the margin and reasoning of
# object_identity's session cache). Missing files, symlinks and files that
# fail to parse are never cached: a schema created or fixed later is picked
# up on the very next call, and an error is raised every time.
#
# Every caller of get_schema/_load_manual_schema was audited (object_records,
# object_field_permissions, object_packages, object_server, object_mcp
# argument-building, and the test suite) and none of them mutate the
# returned dict -- they only read from it (json.dumps for hashing, `.get`
# for field lookups, dict/set comprehensions that copy). So cache hits
# return the cached dict directly rather than paying for a defensive copy;
# if a future caller starts mutating it, that would need revisiting.
_SCHEMA_CACHE: dict[tuple[str, str], tuple[str, tuple[int, int, int, int, int], dict[str, Any]]] = {}
_SCHEMA_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE_MAX_ENTRIES = 4096
_SCHEMA_CACHE_RACY_NS = 50_000_000


class InvalidSchemaNameError(ValueError):
    """Raised when a schema name is not safe for routes or storage."""


class SchemaNotFoundError(LookupError):
    """Raised when a schema cannot be found or derived."""


def validate_schema_name(schema: str) -> bool:
    """Return True when a schema/collection name is route-safe."""
    return object_collections.validate_collection_name(schema)


def list_schemas(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """Return summaries for manual schemas and derived collection schemas."""
    base = Path(base_dir)
    collection_names = object_collections.collection_names(base_dir=base, roots=roots)
    manual_names = set(_iter_manual_schema_names(base))
    schemas = [
        _schema_summary(name, _load_manual_schema(name, base_dir=base), source="manual")
        if name in manual_names
        else _schema_summary(name, _derived_schema(name), source="derived")
        for name in sorted(collection_names | manual_names)
    ]
    return schemas


def list_manual_schemas(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """Every schema file on the box, normalized, by name. One that cannot be
    read is left out (get_schema reports it to whoever asks for it by name)."""
    base = Path(base_dir)
    schemas = []
    for name in _iter_manual_schema_names(base):
        try:
            schema = _load_manual_schema(name, base_dir=base)
        except (OSError, ValueError):
            continue
        if schema is not None:
            schemas.append(schema)
    return schemas


def list_append_storage_collections(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[str]:
    """Return the names of collections whose manual schema currently
    declares ``"storage": "append"``, sorted.

    Only a manual schema file can set `storage` (a derived schema -- a
    collection with no schema file -- always defaults to classic; see
    _collection_storage_mode in object_records.py), so this only needs to
    glob the schemas directory and load each manual schema through
    _load_manual_schema's stat-keyed _SCHEMA_CACHE, rather
    than walking every collection's records directory. Repeated calls
    (e.g. object_records.list_append_collection_stats on every /admin/
    storage poll, or the daemon's compaction pass on every tick) are cheap
    after the first, same as every other schema read in this codebase.
    """
    base = Path(base_dir)
    names = []
    for name in _iter_manual_schema_names(base):
        schema = _load_manual_schema(name, base_dir=base)
        if schema is not None and schema.get("storage") == STORAGE_APPEND:
            names.append(name)
    return sorted(names)


def get_schema(
    schema: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return one manual schema, or an empty derived schema for a collection."""
    cached = _cached_manual_schema(schema, base_dir)
    if cached is not None:
        return cached

    if not validate_schema_name(schema):
        raise InvalidSchemaNameError(f"Invalid schema name: {schema}")

    base = Path(base_dir)
    manual_schema = _load_manual_schema(schema, base_dir=base)
    if manual_schema is not None:
        return manual_schema

    # Not list_collections(): that summarises every object (state, files,
    # logs) to answer a yes/no question about one name.
    if object_collections.is_known_collection(schema, base_dir=base, roots=roots):
        return _derived_schema(schema)

    raise SchemaNotFoundError(f"Schema not found: {schema}")


def replace_schema(
    schema: str,
    payload: Mapping[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Validate and atomically replace a manual schema file."""
    if not validate_schema_name(schema):
        raise InvalidSchemaNameError(f"Invalid schema name: {schema}")

    base = Path(base_dir)
    normalized = normalize_schema(schema, payload, source="manual")
    root = _schema_root(base)
    root.mkdir(parents=True, exist_ok=True)
    path = _schema_path(schema, base)

    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=root,
            prefix=f".{schema}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            json.dump(normalized, tmp, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                Path(tmp_name).unlink()
            except FileNotFoundError:
                pass

    # Hygiene only: the replace above is a new inode, which no cached
    # signature matches, in this process or any other.
    for spelling in {_base_dir_key(base_dir), _base_dir_key(base)}:
        _SCHEMA_CACHE.pop((spelling, schema), None)

    return normalized


def merge_schema_fields(
    base: Mapping[str, Any],
    mine: Mapping[str, Any],
    theirs: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Three-way merge a schema's field list; return (merged_schema, collisions).

    Schemas are additive (docs/upgrade-and-customization.md, Rule 3: Data
    Fields That Survive Schema Upgrades): an operator-added field and a
    package-added field should both survive an upgrade rather than forcing a
    conflict just because *something* changed on both sides. `base` is the
    schema as last recorded in the package baseline, `mine` is the live
    (possibly customized) schema, and `theirs` is the newly shipped schema.

    The result is `dict(theirs)` with `"fields"` replaced by the merged list.
    Field order is theirs' order first, then any mine-only fields appended in
    mine's order. `collisions` names fields that changed incompatibly on both
    sides (same field, no shared ancestor value, and mine != theirs); those
    fields keep the operator's version in `merged_schema`, pending a human
    decision -- callers should treat any non-empty `collisions` as "do not
    apply, park a conflict instead."

    Pure function: no I/O, no validation of the inputs or output.
    """
    base_by = {field["name"]: field for field in (base or {}).get("fields", [])}
    mine_by = {field["name"]: field for field in (mine or {}).get("fields", [])}
    theirs_by = {field["name"]: field for field in (theirs or {}).get("fields", [])}

    theirs_names = [field["name"] for field in (theirs or {}).get("fields", [])]
    mine_names = [field["name"] for field in (mine or {}).get("fields", [])]
    mine_only_names = [name for name in mine_names if name not in theirs_by]
    ordered_names = theirs_names + mine_only_names

    collisions: list[str] = []
    merged_fields: list[dict[str, Any]] = []

    for name in ordered_names:
        b = base_by.get(name)
        m = mine_by.get(name)
        t = theirs_by.get(name)

        if m is not None and t is not None:
            if m == t:
                merged_fields.append(m)
            elif b is not None and m == b:
                # Operator didn't touch it; package changed it.
                merged_fields.append(t)
            elif b is not None and t == b:
                # Package didn't touch it; operator changed it.
                merged_fields.append(m)
            else:
                # Both changed it (or there's no shared base to compare to):
                # a genuine collision. Keep the operator's version pending
                # a resolution, but flag it.
                collisions.append(name)
                merged_fields.append(m)
        elif m is not None:
            # Operator has it, package doesn't (never shipped it, or
            # removed it). Additive-safe: never silently drop a field the
            # operator kept.
            merged_fields.append(m)
        else:
            # Package has it, operator doesn't.
            if b is None:
                # Newly added by the package.
                merged_fields.append(t)
            elif t == b:
                # Operator removed it, package left it unchanged: respect
                # the removal.
                continue
            else:
                # Operator removed it, but the package changed it:
                # collision -- surface it rather than silently resurrect
                # a field the operator deliberately dropped.
                collisions.append(name)
                merged_fields.append(t)

    merged = dict(theirs)
    merged["fields"] = merged_fields
    return merged, collisions


def normalize_schema(
    schema: str,
    payload: Mapping[str, Any],
    *,
    source: str = "manual",
) -> dict[str, Any]:
    """Validate schema metadata and return canonical JSON-compatible data.

    This is the save path (the schema API, replace_schema, package installs
    after check_declaration); reading a stored file goes to _normalize_schema
    directly, so the formula caps below refuse a save but never stop a box
    reading a schema it already holds."""
    if not validate_schema_name(schema):
        raise InvalidSchemaNameError(f"Invalid schema name: {schema}")
    normalized = _normalize_schema(schema, payload, source=source)
    _check_formula_limits(normalized["fields"], schema=schema)
    _check_guarded_starts(normalized["fields"], schema=schema)
    return normalized


def _check_guarded_starts(fields: list[dict[str, Any]], *, schema: str) -> None:
    """A state field whose transitions carry a guard (a ``when`` or a
    ``principal``) must say where a row starts: a ``default``, or a ``""``
    key listing the allowed starts. Without either, a row is created or
    left blank and then moved into whatever the guard protects, or created
    past it. Refused at save and install; a schema already stored is still
    read, and refuses at the write instead (object_records,
    _validate_field_transitions)."""
    for field in fields:
        transitions = field.get("transitions")
        if not isinstance(transitions, dict) or "" in transitions:
            continue
        default = field.get("default")
        if default is not None and str(default) != "":
            continue
        guarded = any(isinstance(entry, Mapping) and (entry.get("when") or entry.get("principal"))
                      for entries in transitions.values() for entry in entries)
        if guarded:
            raise ValueError(
                f"{schema}: field {field.get('name')!r} has guarded transitions but no "
                "default and no \"\" key: add a \"default\" (the state a row starts in) or "
                "a \"\" key in its transitions listing the allowed starts")


def _check_formula_limits(fields: list[dict[str, Any]], *, schema: str) -> None:
    """A formula over the length or nesting cap stores a blank on every
    write (object_computed, "Bounds"); refuse it when it is saved. Only the
    caps: a schema saved through the API, or merged with an operator's
    copy, may hold a formula that does not parse, and that stays a blank
    rather than blocking the save (docs/dron.md "What is refused when the
    schema is saved"). Package declarations are also parsed (_check_computed)."""
    for field in object_computed.formula_fields(fields):
        try:
            object_computed.check_formula_limits(field["formula"])
        except object_computed.FormulaError as exc:
            raise ValueError(f"{schema}: field {field.get('name')!r}: formula refused: {exc}") from None


def _iter_manual_schema_names(base_dir: Path) -> list[str]:
    root = _schema_root(base_dir)
    if not root.exists() or not root.is_dir():
        return []

    names = []
    for path in sorted(root.glob("*.json"), key=lambda item: item.name):
        name = path.stem
        if validate_schema_name(name):
            names.append(name)
    return names


def _base_dir_key(base_dir: Path | str) -> str | None:
    try:
        return os.fspath(base_dir)
    except TypeError:
        return None


def _schema_file_signature(path: str) -> tuple[int, int, int, int, int] | None:
    """(mtime_ns, ctime_ns, size, inode, device) of a regular file, without
    following a symlink; None for a symlink, a directory or nothing."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (info.st_mode & 0o170000) != 0o100000:
        return None
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_dev)


def _cached_manual_schema(schema: str, base_dir: Path | str) -> dict[str, Any] | None:
    """The cached schema when its file still has the stat it was read
    under, else None (which says nothing about whether the schema exists)."""
    try:
        entry = _SCHEMA_CACHE.get((_base_dir_key(base_dir), schema))
    except TypeError:  # an unhashable "name": let validation refuse it
        return None
    if entry is None or _schema_file_signature(entry[0]) != entry[1]:
        return None
    return entry[2]


def _load_manual_schema(schema: str, *, base_dir: Path) -> dict[str, Any] | None:
    cached = _cached_manual_schema(schema, base_dir)
    if cached is not None:
        return cached

    path = _schema_path(schema, base_dir)
    cache_key = (_base_dir_key(base_dir), schema)
    # A miss drops whatever was kept, before anything below can raise: an
    # entry only ever comes back from a successful, settled read.
    _SCHEMA_CACHE.pop(cache_key, None)
    # Signature first, read second (see the note on _SCHEMA_CACHE).
    signature = _schema_file_signature(str(path))
    read_at = time.time_ns()
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Schema path is not a file: {schema}")

    try:
        payload = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Schema file contains invalid JSON: {schema}") from exc

    normalized = _normalize_schema(schema, payload, source="manual")
    if signature is not None and read_at - max(signature[0], signature[1]) >= _SCHEMA_CACHE_RACY_NS:
        with _SCHEMA_CACHE_LOCK:
            if len(_SCHEMA_CACHE) >= _SCHEMA_CACHE_MAX_ENTRIES:
                _SCHEMA_CACHE.clear()
            _SCHEMA_CACHE[cache_key] = (str(path), signature, normalized)
    return normalized


def _derived_schema(schema: str) -> dict[str, Any]:
    return {
        "name": schema,
        "title": _title_from_name(schema),
        "source": "derived",
        "version": 1,
        "fields": [],
        "field_count": 0,
    }


def _schema_summary(
    schema: str,
    payload: dict[str, Any] | None,
    *,
    source: str,
) -> dict[str, Any]:
    active = payload or _derived_schema(schema)
    return {
        "name": active["name"],
        "title": active["title"],
        "source": source,
        "version": active["version"],
        "field_count": active["field_count"],
    }


def _normalize_schema(
    schema: str,
    payload: Any,
    *,
    source: str,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError(f"Schema file must contain an object: {schema}")

    name = _optional_string(payload.get("name")) or _optional_string(payload.get("collection")) or schema
    if name != schema:
        raise ValueError(f"Schema file name does not match schema collection: {schema}")
    if not validate_schema_name(name):
        raise InvalidSchemaNameError(f"Invalid schema name: {name}")

    fields_payload = payload.get("fields", [])
    if not isinstance(fields_payload, list):
        raise ValueError(f"Schema fields must be a list: {schema}")

    fields = [_normalize_field(field, schema=schema) for field in fields_payload]
    _check_required_when_fields(fields, schema=schema)
    normalized = {
        "name": name,
        "title": _optional_string(payload.get("title")) or _title_from_name(name),
        "source": source,
        "version": _optional_int(payload.get("version")) or 1,
        "fields": fields,
        "field_count": len(fields),
    }
    if "storage" in payload:
        storage = payload.get("storage")
        if storage not in VALID_STORAGE_MODES:
            raise ValueError(
                f"Schema storage must be one of {sorted(VALID_STORAGE_MODES)}: {schema}"
            )
        normalized["storage"] = storage
    if "additional_fields" in payload:
        # Interpreted, and a gate (object_records refuses a write naming an
        # undeclared field), so anything but the two words is an error: a
        # misspelt "refused" must not load as "allow".
        additional = payload["additional_fields"]
        if additional not in ADDITIONAL_FIELDS_MODES:
            raise ValueError(
                f'Schema additional_fields must be "allow" or "refuse", not {additional!r}: {schema}')
        normalized["additional_fields"] = additional
    if "unique" in payload:
        unique = _normalize_unique(payload["unique"], schema=schema, fields=fields)
        if unique:
            normalized["unique"] = unique
    if "locked_when" in payload:
        locked_when = _normalize_locked_when(
            payload["locked_when"], schema=schema, declared=[field["name"] for field in fields]
        )
        if locked_when:
            normalized["locked_when"] = locked_when
            _refuse_set_on_create_state_fields(fields, locked_when, schema=schema)
    if "locked_checks" in payload:
        locked_checks = _normalize_locked_checks(payload["locked_checks"], schema=schema)
        if locked_checks:
            normalized["locked_checks"] = locked_checks
    if "subject_exempt" in payload:
        # Why this collection cannot be searched for a person (a privacy
        # export returns the sentence). Must say something: an empty reason
        # is an omission dressed as a declaration.
        reason = payload["subject_exempt"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"Schema subject_exempt must be a sentence saying why: {schema}")
        normalized["subject_exempt"] = reason.strip()
    metadata_keys = (
        "description",
        "permissions",
        "ui",
        "layout",
        "views",
        "forms",
        "search",
        "table",
        "diagram",
        "validation",
        # 10-flow-spec.md's root-level `flow` key (which field on this
        # collection owns a `transitions` map, plus who/what annotations on
        # top of it) -- no shipped schema declares this yet, but it must
        # survive normalization for 60-list-modes-spec.md's board mode to
        # honor its own documented default-group-field chain the moment one
        # does. Passed through unchanged, same as every other metadata key
        # here: this whitelists the key, it does not interpret it.
        "flow",
        # 64-feed-spec.md's root-level `blocks` key (a collection opts into a
        # block -- e.g. `blocks.feed` names the owner/visibility/time fields
        # that make it a feed source). Must survive normalization or install
        # would strip it from the stored schema and the feed would find zero
        # sources. Whitelisted, not interpreted -- same posture as `flow`.
        "blocks",
        # Root-level `capabilities` key: generic per-collection behaviors a
        # collection opts into, wired by the platform rather than hand-built
        # per app (e.g. `capabilities.comments: true` -> the detail page mounts
        # window.dbbasicThread for that record; see app-thread + view_render).
        # Must survive normalization or the flag is stripped on install and the
        # capability never turns on. Whitelisted, not interpreted -- same
        # posture as `flow`/`blocks`.
        "capabilities",
        # Root-level `hooks` key: per-collection pre-write hook declaration
        # (`hooks.before_write` names an object the generic HTTP write path
        # executes synchronously -- reject/transform -- after permission
        # checks, before persist; see object_server._apply_before_write_hook
        # and plan/pre-write-hook-spec.md). Server-side only: deliberately NOT
        # exposed by /api/schema. Whitelisted, not interpreted.
        "hooks",
    )
    for key in metadata_keys:
        if key in payload:
            normalized[key] = _json_compatible(payload[key], field_name=f"{schema}.{key}")
    return normalized


# --- what a package may DECLARE (DRON 0.1, dron/dron-collection.schema.json) ---
#
# _normalize_schema keeps the keys it knows and drops the rest without a
# word. It has to stay that forgiving for what is already on a box (a schema
# an operator saved, the normalized copy every install writes, which adds
# `source` and `field_count`), because a box must not stop reading its own
# data over a key. A package schema is different: it is a declaration about
# to be installed, and a dropped key there is a rule the author believes in
# and the server never applies ("maxlength" for validation.max_length, a
# misspelt "requied"). check_declaration refuses it, naming the key, before
# anything is written; object_packages calls it on every package schema.

DECLARED_ROOT_KEYS = frozenset({
    "$schema", "name", "collection", "title", "description", "version", "storage",
    "additional_fields",
    "fields", "unique", "locked_when", "locked_checks", "subject_exempt", "permissions",
    "ui", "layout", "views", "forms", "search", "table", "diagram", "validation",
    "flow", "blocks", "capabilities", "hooks",
})
DECLARED_FIELD_KEYS = frozenset({
    "name", "type", "required", "label", "description", "relation", "validation",
    "default", "enum", "read_only", "ui", "layout", "permissions", "placeholder", "help",
    "store", "visible_when", "formula", "rollup", "transitions", "subject",
    "set_on_create",
})
# The field types and their aliases; the engine lower-cases whatever it is
# given and treats anything else as text. DRON spells each one way.
DECLARED_FIELD_TYPES = frozenset({
    "text", "textarea", "integer", "int", "number", "float", "currency", "boolean",
    "bool", "date", "datetime", "timestamp", "enum", "computed", "relation",
})
DECLARED_VALIDATION_KEYS = frozenset({
    "min", "max", "exclusive_min", "exclusive_max", "min_length", "max_length",
    "pattern", "required_when",
})
# Spellings the engine still honours in a stored schema but DRON does not
# define, with the DRON spelling to use instead. Refused in a declaration
# like any unknown key, with the right spelling in the message.
FIELD_SYNONYMS = {
    "readonly": "read_only",
    "readOnly": "read_only",
    "computed": '"type": "computed"',
}
VALIDATION_SYNONYMS = {
    "regex": "pattern",
    "required": '"required": true on the field',
    "not_null": '"required": true on the field',
    "choices": '"type": "enum" with an "enum" list on the field',
    "in": '"type": "enum" with an "enum" list on the field',
}
# Root-level objects whose keys DRON closes, and the closed objects inside them.
_DECLARED_ROOT_OBJECTS = {
    "hooks": frozenset({"before_write"}),
    "search": frozenset({"fields", "result_fields"}),
    "capabilities": frozenset({"attachments", "comments", "shareable"}),
    "blocks": frozenset({"feed"}),
    "views": frozenset({
        "list_mode", "list_fields", "detail_fields", "filter_fields", "board", "tree",
        "calendar", "related",
    }),
}
_DECLARED_NESTED_OBJECTS = {
    ("blocks", "feed"): frozenset({
        "owner_field", "time_field", "visibility_field", "visibility_true_value",
        "summary_fields", "link_field",
    }),
    ("views", "board"): frozenset({"group_field"}),
    ("views", "tree"): frozenset({"parent_field"}),
    ("views", "calendar"): frozenset({"date_field"}),
}
_DECLARED_VIEWS_RELATED_KEYS = frozenset({"collection", "fk_field"})
# What `views.list_mode` may be, in the order the DRON schema lists them.
VIEW_LIST_MODES = ("table", "board", "tree", "calendar", "cards", "feed")
_DECLARED_FIELD_OBJECTS = {
    "relation": frozenset({"collection", "display_field", "requires"}),
    "rollup": frozenset({"collection", "fk_field", "op", "field", "where"}),
    "visible_when": frozenset({"field", "equals", "in"}),
}


# A bound (`min`, `max`) is a finite number, or text that reads as one. This is
# the pattern dron-collection.schema.json gives `numericBound`; a test holds the
# two together.
_NUMERIC_BOUND_RE = re.compile(r"^\s*[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?\s*$")


def _is_numeric_bound(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, int):
        return True
    return isinstance(value, str) and _NUMERIC_BOUND_RE.fullmatch(value) is not None


def _one_of(choices: Iterable[str]) -> str:
    """'a, b or c', in the order given."""
    names = list(choices)
    return ", ".join(names[:-1]) + " or " + names[-1]


def _did_you_mean(value: str, choices: Iterable[str]) -> str:
    match = difflib.get_close_matches(value, sorted(choices), n=1, cutoff=0.6)
    return f" (did you mean {match[0]!r}?)" if match else ""


def _refuse_unknown_keys(
    payload: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    where: str,
    synonyms: Mapping[str, str] | None = None,
) -> None:
    for key in payload:
        if key in allowed:
            continue
        if synonyms and key in synonyms:
            raise ValueError(
                f"{where}: {key!r} is not DRON; write {synonyms[key]} instead"
            )
        raise ValueError(f"{where}: unknown key {key!r}{_did_you_mean(str(key), allowed)}")


# The sections of a collection declaration and what each is. A section of the
# wrong shape (`"hooks": "hook_x"`, `"capabilities": ["comments"]`) used to be
# skipped as if it had not been written.
_ROOT_OBJECT_HINTS = {
    "hooks": '{"before_write": "hook_widgets"}',
    "views": '{"list_mode": "table", "list_fields": ["name", "status"]}',
    "search": '{"fields": ["name", "notes"]}',
    "capabilities": '{"comments": true}',
    "blocks": '{"feed": {"owner_field": "owner_id", "time_field": "created_at"}}',
    "forms": '{"default": {"fields": ["name", "status"]}}',
    "ui": "{}", "flow": "{}", "layout": "{}", "table": "{}", "diagram": "{}",
    "validation": "{}", "permissions": "{}",
}
_ROOT_TEXT_KEYS = ("title", "description")
# Lists of field names: root object, key (a path through nested objects).
_FIELD_NAME_LISTS = (
    ("search", "fields"), ("search", "result_fields"), ("views", "list_fields"),
    ("views", "detail_fields"), ("views", "filter_fields"), ("blocks", "feed", "summary_fields"),
)
# One field name each.
_FIELD_NAME_KEYS = (
    ("views", "board", "group_field"), ("views", "tree", "parent_field"),
    ("views", "calendar", "date_field"), ("blocks", "feed", "owner_field"),
    ("blocks", "feed", "time_field"), ("blocks", "feed", "visibility_field"),
    ("blocks", "feed", "link_field"),
)
_NESTED_OBJECT_KEYS = (("views", "board"), ("views", "tree"), ("views", "calendar"), ("blocks", "feed"))


def _dig(payload: Any, path: tuple[str, ...]) -> Any:
    """The value at `path`, or _ABSENT when a step is missing or not an object."""
    node = payload
    for step in path:
        if not isinstance(node, Mapping) or step not in node:
            return _ABSENT
        node = node[step]
    return node


_ABSENT = object()


def _check_sections(schema: str, payload: Mapping[str, Any]) -> None:
    """Every section is the shape DRON gives it: an object, text, a list of
    field names, a field name. The loader skipped a section that was not an
    object and read the rest as written."""
    for key in ("name", "collection"):
        # "" and null fell back to the file's own name, as if unwritten.
        if key in payload:
            _require_collection_name(payload[key], where=schema, key=key, why="name this collection")
    for section in ("unique", "locked_when"):
        entries = payload.get(section)
        for index, entry in enumerate(entries if isinstance(entries, list) else []):
            if isinstance(entry, Mapping) and "message" in entry and not isinstance(entry["message"], str):
                raise ValueError(f"{schema}: {section}[{index}]: message must be text, not {entry['message']!r}")
    for key in _ROOT_TEXT_KEYS:
        if key in payload and not isinstance(payload[key], str):
            raise ValueError(f"{schema}: {key} must be text, not {payload[key]!r}")
    for key, hint in _ROOT_OBJECT_HINTS.items():
        if key in payload and not isinstance(payload[key], Mapping):
            raise ValueError(f"{schema}: {key} must be an object such as {hint}, not {payload[key]!r}")
    forms = payload.get("forms")
    for form_name, form in (forms.items() if isinstance(forms, Mapping) else ()):
        if not isinstance(form, Mapping):
            raise ValueError(f"{schema}: forms.{form_name} must be an object such as "
                             f'{{"fields": ["name"]}}, not {form!r}')
        if "fields" in form:
            _check_name_list(form["fields"], where=f"{schema}: forms.{form_name}.fields")
    for path in _NESTED_OBJECT_KEYS:
        value = _dig(payload, path)
        if value is not _ABSENT and not isinstance(value, Mapping):
            raise ValueError(f"{schema}: {'.'.join(path)} must be an object, not {value!r}")
    for path in _FIELD_NAME_LISTS:
        value = _dig(payload, path)
        if value is not _ABSENT:
            _check_name_list(value, where=f"{schema}: {'.'.join(path)}",
                             at_least_one=path == ("search", "fields"))
    for path in _FIELD_NAME_KEYS:
        value = _dig(payload, path)
        if value is not _ABSENT:
            _require_field_name(value, where=f"{schema}: {'.'.join(path[:-1])}", key=path[-1],
                                why="name a field of this collection")
    feed = _dig(payload, ("blocks", "feed"))
    if isinstance(feed, Mapping):
        for key in ("owner_field", "time_field"):
            if key not in feed:
                raise ValueError(f"{schema}: blocks.feed: no {key} (the field the feed reads)")
        if "visibility_true_value" in feed and not isinstance(feed["visibility_true_value"], str):
            raise ValueError(
                f"{schema}: blocks.feed: visibility_true_value must be text, "
                f"not {feed['visibility_true_value']!r}")
    related = _dig(payload, ("views", "related"))
    if related is not _ABSENT:
        if not isinstance(related, list):
            raise ValueError(f"{schema}: views.related must be a list of "
                             f'{{"collection": ..., "fk_field": ...}}, not {related!r}')
        for index, entry in enumerate(related):
            here = f"{schema}: views.related[{index}]"
            if not isinstance(entry, Mapping):
                raise ValueError(f'{here} must be an object with collection and fk_field, not {entry!r}')
            for key in ("collection", "fk_field"):
                if key not in entry:
                    raise ValueError(f"{here}: no {key}")
            _require_collection_name(entry["collection"], where=here, key="collection",
                                     why="the collection that holds the related rows")
            _require_field_name(entry["fk_field"], where=here, key="fk_field",
                                why="the field there that holds this record's id")


def _check_name_list(value: Any, *, where: str, at_least_one: bool = False) -> None:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of field names such as [\"name\", \"status\"], not {value!r}")
    if at_least_one and not value:
        raise ValueError(f"{where} must name at least one field")
    for item in value:
        if not (isinstance(item, str) and _FIELD_NAME_RE.fullmatch(item)):
            raise ValueError(f"{where}: {item!r} is not a field name ({FIELD_NAME_RULE})")


def check_declaration(schema: str, payload: Any) -> None:
    """Refuse a collection declaration DRON refuses; raise ValueError naming the key path.

    Run before `normalize_schema` on a package's schema file (see the note
    above DECLARED_ROOT_KEYS for why the normalizer itself stays lenient).
    Shapes the normalizer already checks (unique, locked_when, locked_checks,
    transitions) are left to it.
    """
    if not isinstance(payload, Mapping):
        return  # the normalizer refuses it, with its own message
    _refuse_unknown_keys(payload, DECLARED_ROOT_KEYS, where=schema)
    # Values the normalizer would coerce rather than refuse: int("3") and
    # int(2.7) both load, so a version written as text was silently read.
    version = payload.get("version")
    if "version" in payload and (isinstance(version, bool) or not isinstance(version, int)):
        if not (isinstance(version, float) and version.is_integer()):
            raise ValueError(f"{schema}: version {version!r} must be a whole number such as 2")
    _check_sections(schema, payload)
    for key, allowed in _DECLARED_ROOT_OBJECTS.items():
        value = payload.get(key)
        if not isinstance(value, Mapping):
            continue
        _refuse_unknown_keys(value, allowed, where=f"{schema}: {key}")
        if key == "views" and "list_mode" in value and value["list_mode"] not in VIEW_LIST_MODES:
            # Not an error at load: the list drew plain rows with a notice.
            mode = value["list_mode"]
            hint = _did_you_mean(mode, VIEW_LIST_MODES) if isinstance(mode, str) else ""
            raise ValueError(
                f"{schema}: views.list_mode {mode!r} is not a list mode; "
                f"write one of {_one_of(VIEW_LIST_MODES)}{hint}")
        if key == "hooks" and "before_write" in value:
            hook = value["before_write"]
            if not (isinstance(hook, str) and object_collections.validate_collection_name(hook)):
                # Hooks and collections share the object-id shape. A name that
                # is not one never resolves, and a declared hook that fails
                # stops every public write of the collection.
                raise ValueError(
                    f"{schema}: hooks.before_write {hook!r} is not an object id "
                    "(letters, digits and underscores, 1 to 64 characters)")
        for (parent, child), nested in _DECLARED_NESTED_OBJECTS.items():
            if parent == key and isinstance(value.get(child), Mapping):
                _refuse_unknown_keys(value[child], nested, where=f"{schema}: {key}.{child}")
        if key == "views" and isinstance(value.get("related"), list):
            for index, entry in enumerate(value["related"]):
                if isinstance(entry, Mapping):
                    _refuse_unknown_keys(
                        entry, _DECLARED_VIEWS_RELATED_KEYS, where=f"{schema}: views.related[{index}]")
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, Mapping):
        for key, value in capabilities.items():
            if not isinstance(value, bool):
                raise ValueError(f"{schema}: capabilities.{key} must be true or false, not {value!r}")
    fields = payload.get("fields")
    for index, field in enumerate(fields if isinstance(fields, list) else []):
        if not isinstance(field, Mapping):
            continue
        name = field.get("name")
        where = f"{schema}: field {name!r}" if isinstance(name, str) else f"{schema}: fields[{index}]"
        _refuse_unknown_keys(field, DECLARED_FIELD_KEYS, where=where, synonyms=FIELD_SYNONYMS)
        field_type = field.get("type")
        if "type" in field and field_type not in DECLARED_FIELD_TYPES:
            if isinstance(field_type, str) and field_type.strip().lower() in DECLARED_FIELD_TYPES:
                raise ValueError(
                    f"{where}: type {field_type!r} is not DRON; write {field_type.strip().lower()!r}")
            hint = _did_you_mean(field_type, DECLARED_FIELD_TYPES) if isinstance(field_type, str) else ""
            raise ValueError(
                f"{where}: unknown type {field_type!r}{hint} (an unknown type used to be "
                "stored as unchecked text)")
        if "enum" in field and not isinstance(field["enum"], list):
            if isinstance(field["enum"], Mapping) and "values" in field["enum"]:
                raise ValueError(
                    f'{where}: enum {{"values": [...]}} is not DRON; write the list itself, '
                    '"enum": ["draft", "posted"]')
            raise ValueError(f"{where}: enum must be a list of the allowed values")
        # bool("no") is True: a flag written as text made the field required.
        for flag in ("required", "read_only", "set_on_create"):
            if flag in field and not isinstance(field[flag], bool):
                raise ValueError(f"{where}: {flag} must be true or false, not {field[flag]!r}")
        validation = field.get("validation")
        if isinstance(validation, Mapping):
            _refuse_unknown_keys(
                validation, DECLARED_VALIDATION_KEYS, where=f"{where} validation",
                synonyms=VALIDATION_SYNONYMS)
            # The loader left these to the first write, which then refused
            # every value of the field. (exclusive_min and exclusive_max are
            # already judged when the schema is normalized.)
            on_a_date = field_type in DATE_FIELD_TYPES
            for key in ("min", "max", "exclusive_min", "exclusive_max"):
                if on_a_date and key in ("min", "max"):
                    # A date field's bounds are dates (parse_date_bound).
                    if key in validation and parse_date_bound(validation[key]) is None:
                        raise ValueError(
                            f"{where} validation: {_date_bound_refusal(key, validation[key])}")
                    continue
                if key in validation and not _is_numeric_bound(validation[key]):
                    if key in ("min", "max") and parse_date_bound(validation[key]) is not None:
                        raise ValueError(
                            f"{where} validation: {key} {validation[key]!r} is a date bound and "
                            "needs a date or datetime field")
                    raise ValueError(
                        f"{where} validation: {key} must be a number such as 1 or 2.5, "
                        f"not {validation[key]!r} (every value of the field would be refused)")
            _check_validation_text_rules(validation, where=f"{where} validation")
        for key, allowed in _DECLARED_FIELD_OBJECTS.items():
            if isinstance(field.get(key), Mapping):
                _refuse_unknown_keys(field[key], allowed, where=f"{where} {key}")
        _check_field_values(field, where=where)
        _check_computed(field, where=where)
        if "relation" in field:
            _check_relation(field["relation"], where=where)
        if "permissions" in field:
            _check_field_permissions(field["permissions"], where=where)
        _check_guard_variables(field.get("transitions"), where=where)


# The regular-expression dialect of `validation.pattern` (docs/dron.md,
# "Regular expressions"). A pattern is written in a subset that Python's `re`
# and ECMAScript (with the `u` flag, which JSON Schema names) read alike, and
# its meaning is fixed here, not left to the engine underneath:
#
#   - the WHOLE value must match (ECMAScript: `^(?:pattern)$`);
#   - `$` is the end of the value only (Python's `$` also matches before a
#     final newline, so it is compiled as `\Z`);
#   - `.` is any character but the four line ends ECMAScript names
#     (Python's leaves out only `\n`);
#   - `\d` and `\w` are ASCII (`re.ASCII`); `\s` is ECMAScript's white space,
#     which neither of Python's two readings of `\s` is, so it is spelt out.
#
# `portable_pattern_source` is both the check and the translation: it raises
# PatternNotPortable with the reason, or returns the source Python compiles.
PATTERN_DIALECT = "DRON regular expression"
PATTERN_DIALECT_DOC = 'docs/dron.md, "Regular expressions"'

# ECMAScript's WhiteSpace and LineTerminator, as the body of a Python class.
_PATTERN_SPACE = (
    r"\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")
_PATTERN_DOT = r"[^\n\r\u2028\u2029]"
# The characters a backslash may make literal: ECMAScript's syntax characters
# and `/`. Inside a class, `-` too.
_PATTERN_SYNTAX_CHARACTERS = "^$\\.*+?()[]{}|/"
_PATTERN_COUNT_RE = re.compile(r"\{([0-9]+)(,([0-9]*))?\}")
_PATTERN_HEX = frozenset("0123456789abcdefABCDEF")
_PATTERN_ESCAPES_REFUSED = {
    "b": "\\b (a word boundary) is not in the dialect",
    "B": "\\B (not a word boundary) is not in the dialect",
    "A": "\\A is not in the dialect; write ^",
    "Z": "\\Z is not in the dialect; write $",
    "z": "\\z is not in the dialect; write $",
    "k": "a named backreference (\\k) is not in the dialect",
    "p": "a Unicode property (\\p) is not in the dialect; write the characters or ranges",
    "P": "a Unicode property (\\P) is not in the dialect; write the characters or ranges",
    "c": "a control escape (\\c) is not in the dialect; write \\xHH",
    "N": "a named character (\\N) is not in the dialect; write \\uXXXX",
    "U": "\\U is not in the dialect; write the character itself",
    "a": "\\a is not in the dialect; write \\x07",
    "e": "\\e is not in the dialect; write \\x1b",
}


class PatternNotPortable(ValueError):
    """A pattern outside the DRON regular-expression dialect; the text is the reason."""


def _pattern_character(code: int) -> str:
    """One literal character, written so that nothing in it is special to `re`."""
    char = chr(code)
    if char.isascii() and char.isalnum():
        return char
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _pattern_escape(pattern: str, at: int, *, in_class: bool) -> tuple[str, Any, int]:
    """Read the escape whose backslash is at `at`. Returns (kind, value, next
    index): kind "char" with a code point, or "set" with one of d D w W s S."""
    if at + 1 >= len(pattern):
        raise PatternNotPortable("it ends in a backslash with nothing after it")
    char = pattern[at + 1]
    if char in "dDwWsS":
        return "set", char, at + 2
    if char in "tnrfv":
        return "char", ord({"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v"}[char]), at + 2
    if char in "xu":
        width = 2 if char == "x" else 4
        digits = pattern[at + 2:at + 2 + width]
        if len(digits) != width or not set(digits) <= _PATTERN_HEX:
            if char == "u" and pattern[at + 2:at + 3] == "{":
                raise PatternNotPortable(
                    f"\\u{{...}} at position {at} is not in the dialect; write \\uXXXX or the character itself")
            raise PatternNotPortable(
                f"\\{char} at position {at} must be followed by exactly {width} hexadecimal digits")
        code = int(digits, 16)
        if 0xD800 <= code <= 0xDFFF:
            raise PatternNotPortable(
                f"\\u{digits} at position {at} is half of a surrogate pair; write the character itself")
        return "char", code, at + 2 + width
    if char in _PATTERN_SYNTAX_CHARACTERS or (in_class and char == "-"):
        return "char", ord(char), at + 2
    if char in "0123456789":
        if char == "0":
            raise PatternNotPortable(f"\\0 at position {at} is not in the dialect; write \\x00")
        raise PatternNotPortable(f"a backreference (\\{char} at position {at}) is not in the dialect")
    if in_class and char == "b":
        raise PatternNotPortable(f"\\b at position {at} is not in the dialect; write \\x08 for a backspace")
    if char in _PATTERN_ESCAPES_REFUSED:
        raise PatternNotPortable(f"{_PATTERN_ESCAPES_REFUSED[char]} (position {at})")
    if char.isascii() and char.isalnum():
        raise PatternNotPortable(f"the escape \\{char} at position {at} is not in the dialect")
    raise PatternNotPortable(
        f"the escape \\{char} at position {at} is not in the dialect; write {char!r} without the backslash")


def _pattern_class(pattern: str, at: int) -> tuple[str, int]:
    """Read the class whose `[` is at `at`. Returns (Python source, next index)."""
    index = at + 1
    out = ["["]
    if pattern.startswith("^", index):
        out.append("^")
        index += 1
    if pattern.startswith("]", index):
        raise PatternNotPortable(
            f"the class at position {at} is empty, or starts with a ]; write \\] for a literal ]")
    first = True
    while True:
        if index >= len(pattern):
            raise PatternNotPortable(f"the [ at position {at} is never closed")
        char = pattern[index]
        if char == "]":
            out.append("]")
            return "".join(out), index + 1
        if 0xD800 <= ord(char) <= 0xDFFF:
            raise PatternNotPortable(f"half of a surrogate pair at position {index} is not a character")
        if char == "[":
            raise PatternNotPortable(f"a literal [ inside a class is written \\[ (position {index})")
        if char in "&|~" and pattern.startswith(char, index + 1):
            raise PatternNotPortable(
                f"{char}{char} inside a class (position {index}) is not in the dialect")
        if char == "-" and not first and index + 1 < len(pattern) and pattern[index + 1] != "]":
            raise PatternNotPortable(
                f"a literal - inside a class is written first, last or as \\- (position {index})")
        if char == "\\":
            kind, value, index = _pattern_escape(pattern, index, in_class=True)
        else:
            kind, value, index = "char", ord(char), index + 1
        first = False
        is_range = (pattern.startswith("-", index) and index + 1 < len(pattern)
                    and pattern[index + 1] != "]")
        if kind == "set":
            if is_range:
                raise PatternNotPortable(
                    f"\\{value} cannot start a range; write the - last or as \\- (position {index})")
            if value == "S":
                raise PatternNotPortable(
                    "\\S inside a class is not in the dialect; write \\S outside a class, or [^\\s]")
            out.append(_PATTERN_SPACE if value == "s" else f"\\{value}")
            continue
        if not is_range:
            out.append(_pattern_character(value))
            continue
        dash = index
        index += 1
        if pattern[index] == "[":
            raise PatternNotPortable(f"a literal [ inside a class is written \\[ (position {index})")
        if pattern[index] == "\\":
            kind, high, index = _pattern_escape(pattern, index, in_class=True)
        else:
            kind, high, index = "char", ord(pattern[index]), index + 1
        if kind == "set":
            raise PatternNotPortable(
                f"\\{high} cannot end a range; write the - last or as \\- (position {dash})")
        if high < value:
            raise PatternNotPortable(
                f"the range {chr(value)}-{chr(high)} at position {dash - 1} is out of order")
        out.append(f"{_pattern_character(value)}-{_pattern_character(high)}")


def _pattern_group_opening(pattern: str, at: int) -> tuple[str, str]:
    """The `(` at `at`: (the text that opens the group, "group" or "lookahead")."""
    if not pattern.startswith("?", at + 1):
        return "(", "group"
    mark = pattern[at + 2:at + 3]
    if mark == ":":
        return "(?:", "group"
    if mark in ("=", "!"):
        return "(?" + mark, "lookahead"
    if mark == "<" and pattern[at + 3:at + 4] in ("=", "!"):
        raise PatternNotPortable(f"a lookbehind ({pattern[at:at + 4]} at position {at}) is not in the dialect")
    if mark in ("<", "P", "'"):
        raise PatternNotPortable(f"a named group (position {at}) is not in the dialect; write ( or (?:")
    if mark == "#":
        raise PatternNotPortable(f"a comment (?#...) (position {at}) is not in the dialect")
    if mark == ">":
        raise PatternNotPortable(f"an atomic group (?>...) (position {at}) is not in the dialect")
    if mark == "(":
        raise PatternNotPortable(f"a conditional (?(...) (position {at}) is not in the dialect")
    if mark == "":
        raise PatternNotPortable(f"the ( at position {at} is never closed")
    raise PatternNotPortable(
        f"an inline flag ({pattern[at:at + 3]} at position {at}) is not in the dialect; "
        "write both cases, as in [Aa]")


def portable_pattern_source(pattern: str) -> str:
    """The Python `re` source (to compile with `re.ASCII`) that gives `pattern`
    its DRON meaning. Raises PatternNotPortable, with the reason, for a pattern
    outside the dialect."""
    out: list[str] = []
    groups: list[tuple[str, int]] = []
    # What stands just before: "atom" (something a quantifier may repeat),
    # "quantifier", "lazy", or "" / "anchor" / "lookahead" (nothing to repeat).
    before = ""
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if 0xD800 <= ord(char) <= 0xDFFF:
            raise PatternNotPortable(f"half of a surrogate pair at position {index} is not a character")
        count = _PATTERN_COUNT_RE.match(pattern, index) if char == "{" else None
        if char in "*+?" or count:
            if before == "quantifier" and char == "?":
                out.append("?")
                before = "lazy"
                index += 1
                continue
            if before == "quantifier" and char == "+":
                raise PatternNotPortable(
                    f"a possessive quantifier (the + at position {index}) is not in the dialect")
            if before != "atom":
                what = {"anchor": "an anchor cannot be repeated",
                        "lookahead": "a lookahead cannot be repeated",
                        "": f"write \\{char} for a literal {char}"}.get(before, "it follows another quantifier")
                raise PatternNotPortable(
                    f"the {char} at position {index} has nothing to repeat ({what})")
            if count:
                low, high = count.group(1), count.group(3)
                if high and int(high) < int(low):
                    raise PatternNotPortable(
                        f"the count {count.group(0)} at position {index} has its numbers out of order")
                out.append(count.group(0))
                index = count.end()
            else:
                out.append(char)
                index += 1
            before = "quantifier"
            continue
        if char == "{":
            raise PatternNotPortable(
                f"the {{ at position {index} is not a count such as {{2}}, {{2,}} or {{2,5}}; "
                "write \\{ for a literal {")
        if char in "}]":
            raise PatternNotPortable(f"a literal {char} is written \\{char} (position {index})")
        if char == "\\":
            kind, value, index = _pattern_escape(pattern, index, in_class=False)
            if kind == "char":
                out.append(_pattern_character(value))
            elif value in "sS":
                out.append(f"[{'^' if value == 'S' else ''}{_PATTERN_SPACE}]")
            else:
                out.append(f"\\{value}")
            before = "atom"
            continue
        if char == "[":
            source, index = _pattern_class(pattern, index)
            out.append(source)
            before = "atom"
            continue
        if char == "(":
            opening, kind = _pattern_group_opening(pattern, index)
            groups.append((kind, index))
            out.append(opening)
            index += len(opening)
            before = ""
            continue
        if char == ")":
            if not groups:
                raise PatternNotPortable(f"the ) at position {index} closes nothing; write \\) for a literal )")
            kind, _ = groups.pop()
            out.append(")")
            index += 1
            # ECMAScript refuses a repeated lookahead; Python allows it.
            before = "atom" if kind == "group" else "lookahead"
            continue
        if char == "|":
            out.append("|")
            before = ""
        elif char == "^":
            out.append("^")
            before = "anchor"
        elif char == "$":
            out.append("\\Z")
            before = "anchor"
        elif char == ".":
            out.append(_PATTERN_DOT)
            before = "atom"
        else:
            out.append(_pattern_character(ord(char)))
            before = "atom"
        index += 1
    if groups:
        raise PatternNotPortable(f"the ( at position {groups[-1][1]} is never closed")
    return "".join(out)


def pattern_problem(pattern: Any) -> str | None:
    """Why `pattern` is not a DRON regular expression, or None when it is one."""
    if not isinstance(pattern, str):
        return f"it must be text, not {pattern!r}"
    try:
        source = portable_pattern_source(pattern)
    except PatternNotPortable as exc:
        return str(exc)
    try:
        re.compile(source, re.ASCII)
    except (re.error, OverflowError, RecursionError) as exc:
        return f"it does not compile ({exc})"
    return None


_PATTERN_CACHE: dict[str, "re.Pattern[str]"] = {}
_PATTERN_CACHE_LIMIT = 512


def compile_pattern(pattern: str) -> "re.Pattern[str]":
    """The compiled form the engine matches a value against, with `fullmatch`.

    A pattern in the dialect gets the dialect's meaning. One outside it can
    only come from a schema already stored on the box or saved through the
    schema API (a package declaring it is refused at install): it is read with
    Python's `re` exactly as it was before the dialect existed, so a box keeps
    reading its own schemas. Raises `re.error` for a pattern `re` refuses."""
    compiled = _PATTERN_CACHE.get(pattern)
    if compiled is None:
        try:
            compiled = re.compile(portable_pattern_source(pattern), re.ASCII)
        except (PatternNotPortable, re.error, OverflowError, RecursionError):
            compiled = re.compile(pattern)
        if len(_PATTERN_CACHE) >= _PATTERN_CACHE_LIMIT:
            _PATTERN_CACHE.clear()
        _PATTERN_CACHE[pattern] = compiled
    return compiled


def pattern_matches(pattern: str, value: str) -> bool:
    """Whether the whole of `value` matches `pattern` (docs/dron.md, "Regular
    expressions"). Raises `re.error` for a pattern that cannot be compiled."""
    return compile_pattern(pattern).fullmatch(value) is not None


def _check_validation_text_rules(validation: Mapping[str, Any], *, where: str) -> None:
    """`min_length` and `max_length` are whole numbers of at least 0, and
    `pattern` is a regular expression. The engine cut 2.5 to 2, read "3" as 3
    and True as 1, and refused every write of the field for a pattern that
    would not compile."""
    for key in ("min_length", "max_length"):
        if key not in validation:
            continue
        value = validation[key]
        whole = isinstance(value, int) and not isinstance(value, bool) or (
            isinstance(value, float) and value.is_integer())
        if not whole or value < 0:
            raise ValueError(
                f"{where}: {key} must be a whole number of at least 0 such as 3, not {value!r}")
    if "pattern" in validation:
        pattern = validation["pattern"]
        if not isinstance(pattern, str):
            raise ValueError(f"{where}: pattern must be text holding a regular expression, not {pattern!r}")
        problem = pattern_problem(pattern)
        if problem:
            raise ValueError(
                f"{where}: pattern {pattern!r} is not a {PATTERN_DIALECT}: {problem}. "
                f"The dialect is in {PATTERN_DIALECT_DOC}")


def _check_field_values(field: Mapping[str, Any], *, where: str) -> None:
    """The plain values of a field are the kind DRON gives them. The loader
    stored a label that was a number, a default that was a list, a ui that was
    text and a validation that was not an object, and the engine then ignored
    or tripped over them."""
    for key in ("label", "help", "placeholder", "description"):
        if key in field and not isinstance(field[key], str):
            raise ValueError(f"{where}: {key} must be text, not {field[key]!r}")
    if "default" in field and not (
        field["default"] is None or isinstance(field["default"], (str, int, float, bool))
    ):
        raise ValueError(
            f"{where}: default must be one text, number or true/false value (or null), "
            f"not {field['default']!r}")
    for key in ("ui", "layout", "validation"):
        if key in field and not isinstance(field[key], Mapping):
            raise ValueError(f"{where}: {key} must be an object, not {field[key]!r}")
    if "enum" in field and isinstance(field["enum"], list):
        values = field["enum"]
        if not values:
            raise ValueError(f"{where}: enum must list at least one allowed value")
        for index, value in enumerate(values):
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError(
                    f"{where}: enum value {value!r} must be text, a number or true/false")
            if any(type(value) is type(other) and value == other for other in values[:index]):
                raise ValueError(f"{where}: enum value {value!r} is listed twice")
    if "store" in field and field["store"] != "extra":
        raise ValueError(f'{where}: store must be "extra" (the only value DRON defines), not {field["store"]!r}')
    if "visible_when" in field:
        _check_visible_when(field["visible_when"], where=where)


def _check_visible_when(rule: Any, *, where: str) -> None:
    here = f"{where} visible_when"
    if not isinstance(rule, Mapping):
        raise ValueError(
            f'{here} must be an object such as {{"field": "kind", "equals": "asset"}}, not {rule!r}')
    if "field" not in rule:
        raise ValueError(f"{here}: no field (the field whose value decides whether this one shows)")
    _require_field_name(rule["field"], where=here, key="field", why="name another field of this collection")
    if "equals" in rule and not isinstance(rule["equals"], str):
        raise ValueError(f"{here}: equals must be text, not {rule['equals']!r}")
    if "in" in rule:
        listed = rule["in"]
        if not (isinstance(listed, list) and all(isinstance(item, str) for item in listed)):
            raise ValueError(f"{here}: in must be a list of text values, not {listed!r}")


FIELD_NAME_RULE = "letters, digits and underscores, not starting with a digit, 1 to 64 characters"
COLLECTION_NAME_RULE = "letters, digits and underscores, 1 to 64 characters"


def _require_field_name(value: Any, *, where: str, key: str, why: str) -> None:
    if not (isinstance(value, str) and _FIELD_NAME_RE.fullmatch(value)):
        raise ValueError(f"{where}: {key} {value!r} is not a field name ({FIELD_NAME_RULE}); {why}")


def _require_collection_name(value: Any, *, where: str, key: str, why: str) -> None:
    if not (isinstance(value, str) and object_collections.validate_collection_name(value)):
        raise ValueError(f"{where}: {key} {value!r} is not a collection name ({COLLECTION_NAME_RULE}); {why}")


def _check_computed(field: Mapping[str, Any], *, where: str) -> None:
    """A formula or a rollup is filled in only on a computed field (the engine
    kept the key on any other and the field stayed blank), and a rollup the
    engine cannot compute (no collection, fk_field or op, an op it does not
    know, a sum with no field) was skipped without a word."""
    field_type = field.get("type")
    for key in ("formula", "rollup"):
        if key in field and field_type != "computed":
            shown = f"type {field_type!r}" if "type" in field else "type 'text' (the default)"
            raise ValueError(
                f'{where}: {key} is only evaluated on a field with "type": "computed", '
                f'and this one is {shown}')
    formula = field.get("formula")
    if isinstance(formula, str) and formula.strip() and "rollup" not in field:
        # A package's formula is held to the grammar: one that cannot run
        # would store a blank on every write. (A schema already on a box is
        # not: normalize_schema checks only the caps.)
        try:
            object_computed.check_formula(formula)
        except object_computed.FormulaError as exc:
            raise ValueError(f"{where}: formula {formula[:80]!r} does not run: {exc}") from None
    if "rollup" not in field:
        return
    if "formula" in field:
        # Rollups are applied first and then formulas, so the formula's result
        # replaced the rollup's: one of the two never showed.
        raise ValueError(
            f"{where}: has both a formula and a rollup; a computed field has one or the other "
            "(the formula's result would replace the rollup's)")
    rollup = field["rollup"]
    here = f"{where} rollup"
    ops = _one_of(sorted(object_computed.ROLLUP_OPS))
    if not isinstance(rollup, Mapping):
        raise ValueError(
            f"{here} must be an object with collection, fk_field and op, not {rollup!r}")
    for key, meaning in (
        ("collection", "the child collection to aggregate"),
        ("fk_field", "the child field that holds this record's id"),
        ("op", f"write one of {ops}"),
    ):
        if key not in rollup:
            raise ValueError(f"{here}: no {key} ({meaning})")
    op = rollup["op"]
    if op not in object_computed.ROLLUP_OPS:
        if isinstance(op, str) and op.strip().lower() in object_computed.ROLLUP_OPS:
            raise ValueError(f"{here}: op {op!r} is not DRON; write {op.strip().lower()!r}")
        hint = _did_you_mean(op, object_computed.ROLLUP_OPS) if isinstance(op, str) else ""
        raise ValueError(f"{here}: op {op!r} is not a rollup op; write one of {ops}{hint}")
    if op != "count" and "field" not in rollup:
        raise ValueError(
            f"{here}: op {op!r} needs a field, the child field it aggregates "
            "(only count works without one)")
    # The three names the engine would look up in the child collection.
    _require_collection_name(
        rollup["collection"], where=here, key="collection", why="no such collection can exist")
    _require_field_name(
        rollup["fk_field"], where=here, key="fk_field", why="no such field can exist")
    if "field" in rollup:
        _require_field_name(rollup["field"], where=here, key="field", why="no such field can exist")
    if "where" in rollup:
        narrow = rollup["where"]
        if not isinstance(narrow, Mapping):
            raise ValueError(
                f'{here}: where must be an object of child field to the one value it must equal, '
                f'such as {{"status": "paid"}}, not {narrow!r} (it would be ignored and every child row counted)')
        for name, wanted in narrow.items():
            _require_field_name(name, where=here, key="where field", why="no such field can exist")
            if not isinstance(wanted, (str, int, float)):  # a bool is an int
                raise ValueError(
                    f"{here}: where.{name} must be one text, number or true/false value, not {wanted!r}")


def _check_relation(relation: Any, *, where: str) -> None:
    """A relation names the collection its ids must exist in: a bare name, or
    {"collection": name, ...}. Without one the loader read the field as fine
    and refused every record written to it ("has an invalid collection")."""
    if isinstance(relation, Mapping):
        if "collection" not in relation:
            raise ValueError(
                f"{where} relation: no collection (name the collection the id must exist in, "
                '{"collection": "projects"})')
        target = relation["collection"]
    elif isinstance(relation, str):
        target = relation
    else:
        raise ValueError(
            f"{where} relation must be a collection name or an object with a collection, "
            f"not {relation!r}")
    if not (isinstance(target, str) and object_collections.validate_collection_name(target)):
        raise ValueError(
            f"{where} relation: collection {target!r} is not a collection name "
            "(letters, digits and underscores, 1 to 64 characters)")
    if isinstance(relation, Mapping) and "display_field" in relation:
        _require_field_name(
            relation["display_field"], where=f"{where} relation", key="display_field",
            why="it names the field of the related record shown in its place")


# The three access levels of a field's `permissions` (DRON's fieldAccess).
FIELD_ACCESS_LEVELS = ("edit", "read", "hidden")


def _check_access_level(value: Any, *, where: str) -> None:
    if isinstance(value, str) and value in FIELD_ACCESS_LEVELS:
        return
    if not isinstance(value, str):
        raise ValueError(f"{where}: access must be edit, read or hidden, not {value!r}")
    import object_field_permissions  # it imports this module, so not at the top

    engine_level = object_field_permissions.access_level(value)
    if engine_level is not None:
        raise ValueError(f"{where}: {value!r} is not DRON; write {engine_level!r}")
    raise ValueError(
        f"{where}: {value!r} is not an access level; write edit, read or hidden"
        f"{_did_you_mean(value, FIELD_ACCESS_LEVELS)}")


def _engine_access_level(spelling: str) -> str | None:
    import object_field_permissions  # it imports this module, so not at the top

    return object_field_permissions.access_level(spelling)


def _check_field_permissions(permissions: Any, *, where: str) -> None:
    """A field's `permissions` is an access level for everyone, or an object of
    principal to level (plus `default` and `roles`). The loader read a level it
    did not know only when a request first touched the field, and then failed."""
    if isinstance(permissions, str):
        return _check_access_level(permissions, where=f"{where} permissions")
    if not isinstance(permissions, Mapping):
        raise ValueError(
            f"{where} permissions must be an access level (edit, read or hidden) "
            f"or an object of principal to level, not {permissions!r}")
    for key, value in permissions.items():
        here = f"{where} permissions.{key}"
        if key == "roles":
            if not isinstance(value, Mapping):
                raise ValueError(f"{here}: must be an object of role name to access level")
            for role, level in value.items():
                _check_access_level(level, where=f"{here}.{role}")
        elif isinstance(value, list) and key != "default":
            # An access level mapped to the principals it applies to. The
            # engine reads a list only under these three keys; under any other
            # it raised at the first request that touched the field.
            if key not in FIELD_ACCESS_LEVELS:
                engine_level = _engine_access_level(key)
                if engine_level is not None:
                    raise ValueError(f"{here}: {key!r} is not DRON; write {engine_level!r} for a list of principals")
                raise ValueError(
                    f"{here}: a list of principals belongs under edit, read or hidden, as "
                    f'{{"edit": [{key!r}]}}; give a principal one access level instead, as {{{key!r}: "read"}}')
            if not all(isinstance(item, str) and item for item in value):
                raise ValueError(f"{here}: a principal must be non-empty text, in {value!r}")
        else:
            _check_access_level(value, where=here)


# --- warnings: a schema that saves and works, but probably not as meant ----------
#
# The schema's half of object_permissions.policy_warnings, and the same
# contract: a warning refuses nothing and changes nothing. It is returned in
# the PUT /schemas answer ("warnings") and listed for every schema file in
# GET /permissions/status ("schemas.warnings") and the startup log. Each
# check is one function in _SCHEMA_CHECKS; to warn about something new,
# write the function and add it there.


def _schema_warning(schema: Mapping[str, Any], field: str | None, key: str,
                    message: str, today: str, fix: str) -> dict[str, Any]:
    return {"collection": schema.get("name"), "field": field, "key": key, "message": message,
            "today": today, "fix": fix, "serious": False, "kind": "warning"}


def _warn_field_permission_roles(schema: Mapping[str, Any], *, known_roles: Collection[str] | None,
                                 stored_fields: Collection[str] | None) -> list[dict[str, Any]]:
    """A role in a field's `permissions` that nobody holds and nothing else
    names. Found by a simulation: `"edit": ["role:owner", "role:employe"]`
    saved without a word and the employee lost the field, with a 403 that
    could not say why. The policy has warned about the same mistake in a
    rule since its warnings were written; a schema did not."""
    if known_roles is None:
        return []
    import object_field_permissions  # it imports this module, so not at the top

    out: list[dict[str, Any]] = []
    for field in schema.get("fields") or []:
        if not isinstance(field, Mapping) or field.get("permissions") is None:
            continue
        name = str(field.get("name", ""))
        try:
            entries = object_field_permissions.permission_entries(field["permissions"], field_name=name)
        except ValueError:
            continue  # unreadable: the write path refuses it, by name, on its own
        seen: set[str] = set()
        for principal, access in entries:
            role = principal.removeprefix("role:")
            if not principal.startswith("role:") or role in known_roles or role in seen:
                continue
            seen.add(role)
            close = difflib.get_close_matches(role, sorted(set(known_roles) | {"default"}), n=1, cutoff=0.6)
            out.append(_schema_warning(
                schema, name, "permissions",
                f"field {name!r} gives {access!r} to the role {role!r}, which no user holds and "
                "the policy does not name",
                f"nobody is {role!r}, so this entry applies to nobody; whoever it was meant for "
                f"gets the field's default access to {name!r} instead",
                "check the spelling" + (f"; did you mean {close[0]!r}?" if close else "")
                + ", or give the role to a user"))
    return out


def _warn_undeclared_stored_fields(schema: Mapping[str, Any], *, known_roles: Collection[str] | None,
                                   stored_fields: Collection[str] | None) -> list[dict[str, Any]]:
    """Columns the records file holds that the schema does not declare.
    Found by a simulation: a customer sent `"is_admin": true` with an order;
    it was stored and every other row gained an empty `is_admin`. A schema
    is loose by design (a field not declared can still be stored, and
    packages and imports rely on it), so nothing is refused unless the
    schema says `"additional_fields": "refuse"`; this says what is there."""
    declared = {field.get("name") for field in schema.get("fields") or [] if isinstance(field, Mapping)}
    if stored_fields is None or not declared:
        return []
    extra = sorted(set(stored_fields) - declared - _UNDECLARED_BY_DESIGN)
    if not extra:
        return []
    refusing = schema.get("additional_fields") == ADDITIONAL_FIELDS_REFUSE
    return [_schema_warning(
        schema, None, "fields",
        f"{schema.get('name')} records hold {len(extra)} field(s) the schema does not declare: "
        + ", ".join(extra[:12]) + (" ..." if len(extra) > 12 else ""),
        "every row carries these columns, and the schema checks nothing about them: no type, no "
        "validation, no field permissions"
        + ("; new writes naming them are refused (additional_fields is \"refuse\")" if refusing
           else "; anyone who may write a record may set them, or add another"),
        "declare the fields you want in the schema"
        + ("" if refusing else '; to refuse a write that names an undeclared field, add '
                               '"additional_fields": "refuse" to the schema')
        + " -- columns already stored stay until they are removed")]


# `id` every record has; `extra` is the JSON column `store: extra` fields live in.
_UNDECLARED_BY_DESIGN = frozenset({"id", "extra"})

_SCHEMA_CHECKS = (
    _warn_field_permission_roles,
    _warn_undeclared_stored_fields,
)


def schema_warnings(
    schema: Any,
    *,
    known_roles: Collection[str] | None = None,
    stored_fields: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """The warnings for one (normalized) schema; changes and refuses nothing.

    `known_roles` are the roles some user holds or the policy names; None
    skips the role check. `stored_fields` are the columns the collection's
    records file holds; None skips the undeclared-field check."""
    if not isinstance(schema, Mapping):
        return []
    warnings: list[dict[str, Any]] = []
    for check in _SCHEMA_CHECKS:
        warnings.extend(check(schema, known_roles=known_roles, stored_fields=stored_fields))
    return warnings


def _check_guard_variables(transitions: Any, *, where: str) -> None:
    """A guard value starting with $ must be one of the row-filter variables.
    Anything else ("$userid") is compared literally, so the move can never
    happen; DRON refuses it, and so does a package install."""
    if not isinstance(transitions, Mapping):
        return
    for from_value, entries in transitions.items():
        for entry in entries if isinstance(entries, list) else []:
            when = entry.get("when") if isinstance(entry, Mapping) else None
            for key, value in (when.items() if isinstance(when, Mapping) else ()):
                if isinstance(value, str) and value.startswith("$") and (
                    value not in object_permissions.FILTER_VARIABLES
                ):
                    raise ValueError(
                        f"{where} transitions[{from_value!r}] when.{key}: {value!r} is not a "
                        f"$-variable{_did_you_mean(value, object_permissions.FILTER_VARIABLES)} "
                        "(it would be compared literally and the move could never happen)"
                    )


def normalize_declaration(schema: str, payload: Any) -> dict[str, Any]:
    """A package's schema file: held to DRON, then normalized."""
    check_declaration(schema, payload)
    return normalize_schema(schema, payload, source="manual")


_UNIQUE_KEYS = frozenset({"fields", "scope", "ignore_case", "message"})


def _normalize_unique(
    value: Any,
    *,
    schema: str,
    fields: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate a root-level ``unique`` declaration; return its canonical form.

        "unique": [
          {"fields": ["event_id"], "scope": ["owner_id"]},
          {"fields": ["code"], "ignore_case": true, "message": "..."}
        ]

    Each entry says: no two records may hold the same ``fields`` values
    (within the same ``scope`` values, when a scope is given). It is
    enforced by object_records inside the write lock -- see
    object_records._check_unique_constraints for what counts as "the same"
    and why a hook could not do this.

    Unlike the keys below, this one is INTERPRETED, and it is a gate, so
    it is validated strictly and anything unenforceable is an error rather
    than a constraint that quietly is not there:

    - An entry must be an object. A bare name or list of names is refused
      because it has two readings (`["owner_id", "event_id"]`: one
      compound key, or two keys?) and the wrong one makes owner_id unique
      -- every owner limited to one row.
    - Unknown keys are refused: `ignore_cas` must not load as
      case-sensitive.
    - `id` is refused (already unique). A computed field is refused (the
      server writes it, and a rollup recompute is not a moment to refuse a
      write). A `store: extra` field is refused (its value lives inside
      the JSON `extra` column, which the index does not read).

    A named field does NOT have to be declared in ``fields``: records
    accept undeclared columns, and a constraint over one is enforceable.
    The canonical form always carries `scope` and `ignore_case`, so a
    stored (already normalized) schema normalizes to itself.
    """
    where = f"Schema unique constraint in {schema}"
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of objects")

    by_name = {field["name"]: field for field in fields}
    normalized: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            raise ValueError(
                f'{where} must be an object like {{"fields": ["a"], "scope": ["b"]}}, '
                f"got {entry!r}"
            )
        unknown = sorted(str(key) for key in entry if key not in _UNIQUE_KEYS)
        if unknown:
            raise ValueError(f"{where} has unknown keys: {', '.join(unknown)}")

        names: dict[str, list[str]] = {}
        for key in ("fields", "scope"):
            listed = entry.get(key, [])
            if not isinstance(listed, list) or not all(
                isinstance(name, str) and _FIELD_NAME_RE.fullmatch(name) for name in listed
            ):
                raise ValueError(f"{where}: '{key}' must be a list of field names")
            names[key] = list(listed)
        if not names["fields"]:
            raise ValueError(f"{where}: 'fields' must name at least one field")

        every = names["fields"] + names["scope"]
        if len(set(every)) != len(every):
            raise ValueError(f"{where} names a field more than once: {', '.join(every)}")
        for name in every:
            if name == "id":
                raise ValueError(f"{where}: 'id' is already unique")
            declared = by_name.get(name)
            if declared is None:
                continue
            if str(declared.get("type") or "").lower() == "computed" or declared.get("computed"):
                raise ValueError(f"{where}: '{name}' is computed and cannot be constrained")
            if declared.get("store") == "extra":
                raise ValueError(
                    f"{where}: '{name}' is stored in extra and cannot be constrained"
                )

        ignore_case = entry.get("ignore_case", False)
        if not isinstance(ignore_case, bool):
            raise ValueError(f"{where}: 'ignore_case' must be true or false")
        constraint: dict[str, Any] = {
            "fields": names["fields"],
            "scope": names["scope"],
            "ignore_case": ignore_case,
        }
        if entry.get("message") is not None:
            message = entry["message"]
            if not isinstance(message, str) or not message.strip():
                raise ValueError(f"{where}: 'message' must be a non-empty string")
            constraint["message"] = message.strip()
        normalized.append(constraint)
    return normalized


_LOCKED_WHEN_KEYS = frozenset({"when", "except", "fields", "allow_delete", "message"})


def _normalize_locked_when(
    value: Any, *, schema: str, declared: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Validate a root-level ``locked_when`` declaration; return its canonical form.

        "locked_when": [
          {"when": {"status": ["approved", "billed"]},
           "except": ["status", "invoice_id", "notes"]}
        ]

    Each rule says: while the stored record has ``when`` (every named field
    holding one of its listed values), an update may change only the
    ``except`` fields, and the record cannot be deleted unless
    ``allow_delete`` is true. Enforced by object_records inside the write
    lock -- see object_records._check_record_locks.

    This is docs/logic-decisions.md #5's "working name `locked_when`",
    promoted from the per-module hooks once three of them carried the same
    allow-list, and its three open questions answered by what those hooks
    actually do: it locks per RECORD with an allow-list of fields (not a
    list of locked fields -- a new field added to the schema is frozen by
    default, which is the safe direction); nobody bypasses it; and it
    composes with `transitions` by leaving `status` to them (put the state
    field in ``except`` and the transitions map decides which moves out of
    the state are legal -- leave it out and the state is terminal).

    Validated strictly, like `unique`: this is a gate, so a rule that
    cannot be read is an error, never "no rule". In particular ``when``
    must name at least one field -- an always-true rule is not a state,
    and `{"when": {}}` is what a mistyped rule looks like.

    The opposite form freezes only some fields: ``"fields": ["title",
    "description"]`` means an update to a settled record may change anything
    EXCEPT those. A rule names ``except`` (an allow-list: everything else is
    frozen, new fields included) or ``fields`` (a deny-list: only these are
    frozen, new fields stay editable), never both. ``fields`` must be a
    non-empty list of declared fields (``declared``, when the caller knows
    them): a misspelt name there would leave the field editable, the
    dangerous direction, so it is refused rather than ignored.

    Canonical form: ``when`` values are always lists; ``allow_delete`` is
    always present; a rule carries ``except`` (always, default ``[]``) or,
    when it was written with ``fields``, ``fields`` and no ``except``.
    """
    where = f"Schema locked_when rule in {schema}"
    declared_names = None if declared is None else set(declared)
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of objects")

    normalized: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            raise ValueError(
                f'{where} must be an object like {{"when": {{"status": "posted"}}}}, got {entry!r}'
            )
        unknown = sorted(str(key) for key in entry if key not in _LOCKED_WHEN_KEYS)
        if unknown:
            raise ValueError(f"{where} has unknown keys: {', '.join(unknown)}")

        when_payload = entry.get("when")
        if not isinstance(when_payload, Mapping) or not when_payload:
            raise ValueError(f"{where}: 'when' must name at least one field and its value(s)")
        when: dict[str, list[str]] = {}
        for name, wanted in when_payload.items():
            if not isinstance(name, str) or not _FIELD_NAME_RE.fullmatch(name):
                raise ValueError(f"{where}: 'when' has an invalid field name: {name!r}")
            values = [wanted] if isinstance(wanted, str) else wanted
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(item, str) for item in values)
            ):
                raise ValueError(
                    f"{where}: 'when.{name}' must be a string or a non-empty list of strings"
                )
            when[name] = list(values)

        if "fields" in entry and "except" in entry:
            raise ValueError(
                f"{where}: use 'except' (freeze everything but these) or 'fields' "
                "(freeze only these), not both"
            )
        allow_delete = entry.get("allow_delete", False)
        if not isinstance(allow_delete, bool):
            raise ValueError(f"{where}: 'allow_delete' must be true or false")

        if "fields" in entry:
            frozen = entry["fields"]
            if (
                not isinstance(frozen, list)
                or not frozen
                or not all(
                    isinstance(name, str) and _FIELD_NAME_RE.fullmatch(name) for name in frozen
                )
            ):
                raise ValueError(f"{where}: 'fields' must be a non-empty list of field names")
            if "id" in frozen:
                raise ValueError(f"{where}: 'fields' cannot name 'id'")
            if declared_names is not None:
                unknown = sorted({name for name in frozen if name not in declared_names})
                if unknown:
                    raise ValueError(
                        f"{where}: 'fields' names {', '.join(unknown)}, "
                        f"which is not a field of {schema}"
                    )
            rule: dict[str, Any] = {
                "when": when,
                "fields": list(dict.fromkeys(frozen)),
                "allow_delete": allow_delete,
            }
        else:
            allowed = entry.get("except", [])
            if not isinstance(allowed, list) or not all(
                isinstance(name, str) and _FIELD_NAME_RE.fullmatch(name) for name in allowed
            ):
                raise ValueError(f"{where}: 'except' must be a list of field names")
            rule = {
                "when": when,
                "except": list(allowed),
                "allow_delete": allow_delete,
            }
        if entry.get("message") is not None:
            message = entry["message"]
            if not isinstance(message, str) or not message.strip():
                raise ValueError(f"{where}: 'message' must be a non-empty string")
            rule["message"] = message.strip()
        normalized.append(rule)
    return normalized


_LOCKED_CHECK_KEYS = frozenset({"name", "object", "function", "reads", "lock", "on"})
_LOCKED_CHECK_ON_KEYS = frozenset({"create", "update", "delete"})
_LOCKED_CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_LOCK_NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_FUNCTION_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
# What a check function may NOT be: an object's request verbs and its
# pre-write hook are code paths that answer callers and may write. A check
# is its own, read-only function.
_NOT_A_CHECK_FUNCTION = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "COUNT",
                                   "BEFORE_WRITE"})
DEFAULT_CHECK_FUNCTION = "LOCKED_CHECK"


def _normalize_locked_checks(value: Any, *, schema: str) -> list[dict[str, Any]]:
    """Validate a root-level ``locked_checks`` declaration; return its canonical form.

        "locked_checks": [
          {"name": "overpayment",
           "object": "hook_payments",
           "function": "LOCKED_CHECK",
           "reads": ["invoices", "invoice_lines", "refunds"],
           "lock": "ledger",
           "on": {"create": true, "update": ["amount_cents", "invoice_id"], "delete": true}}
        ]

    Each entry names a read-only function an installed object ships, which
    object_records calls INSIDE the write lock for the writes ``on`` selects
    -- every writer, hooked or not -- with every collection in ``reads``
    held still by the named ``lock`` (see object_records._run_locked_checks
    and docs/validation-and-logic.md, "Locked checks").

    Validated strictly, like `unique`: an unreadable declaration is an
    error, never "no check". ``reads`` is what decides which OTHER writers
    take the lock, so a misspelled collection there would silently leave a
    ceiling input unlocked; it must be a list of valid collection names.

    Canonical form: every key present; ``reads`` sorted without repeats;
    ``lock`` defaults to the declaring collection's name, ``function`` to
    LOCKED_CHECK, ``name`` to the object id; ``on`` keys default to true and
    ``on.update`` is true (any change) or a sorted list of field names.
    """
    where = f"Schema locked_checks entry in {schema}"
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of objects")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            raise ValueError(f'{where} must be an object like {{"object": "hook_x", '
                             f'"reads": ["y"]}}, got {entry!r}')
        unknown = sorted(str(key) for key in entry if key not in _LOCKED_CHECK_KEYS)
        if unknown:
            raise ValueError(f"{where} has unknown keys: {', '.join(unknown)}")

        object_id = entry.get("object")
        if not isinstance(object_id, str) or not object_collections.validate_object_id(object_id):
            raise ValueError(f"{where}: 'object' must name an installed object")
        name = entry.get("name", object_id)
        if not isinstance(name, str) or not _LOCKED_CHECK_NAME_RE.fullmatch(name):
            raise ValueError(f"{where}: 'name' must be letters, digits and underscores")
        if name in seen:
            raise ValueError(f"{where}: two checks are named {name!r}")
        seen.add(name)

        function = entry.get("function", DEFAULT_CHECK_FUNCTION)
        if not isinstance(function, str) or not _FUNCTION_NAME_RE.fullmatch(function):
            raise ValueError(f"{where}: 'function' must be a function name")
        if function.upper() in _NOT_A_CHECK_FUNCTION:
            raise ValueError(f"{where}: 'function' may not be {function}; a check is its own "
                             "read-only function, not a request handler or a hook")

        reads = entry.get("reads", [])
        if not isinstance(reads, list) or not all(
            isinstance(item, str) and object_collections.validate_collection_name(item)
            for item in reads
        ):
            raise ValueError(f"{where}: 'reads' must be a list of collection names")

        lock = entry.get("lock", schema)
        if not isinstance(lock, str) or not _LOCK_NAME_RE.fullmatch(lock):
            raise ValueError(f"{where}: 'lock' must be lower-case letters, digits and underscores")

        on_payload = entry.get("on", {})
        if not isinstance(on_payload, Mapping):
            raise ValueError(f"{where}: 'on' must be an object")
        unknown = sorted(str(key) for key in on_payload if key not in _LOCKED_CHECK_ON_KEYS)
        if unknown:
            raise ValueError(f"{where}: 'on' has unknown keys: {', '.join(unknown)}")
        on: dict[str, Any] = {}
        for key in ("create", "delete"):
            flag = on_payload.get(key, True)
            if not isinstance(flag, bool):
                raise ValueError(f"{where}: 'on.{key}' must be true or false")
            on[key] = flag
        update = on_payload.get("update", True)
        if isinstance(update, list):
            if not update or not all(
                isinstance(item, str) and _FIELD_NAME_RE.fullmatch(item) for item in update
            ):
                raise ValueError(f"{where}: 'on.update' must be true, false or a non-empty "
                                 "list of field names")
            update = sorted(set(update))
        elif not isinstance(update, bool):
            raise ValueError(f"{where}: 'on.update' must be true, false or a list of field names")
        on["update"] = update
        if not (on["create"] or on["delete"] or on["update"]):
            raise ValueError(f"{where}: 'on' selects no write at all")

        normalized.append({
            "name": name,
            "object": object_id,
            "function": function,
            "reads": sorted(set(reads)),
            "lock": lock,
            "on": on,
        })
    return normalized


def _normalize_field(payload: Any, *, schema: str) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError(f"Schema field must be an object: {schema}")

    name = _optional_string(payload.get("name"))
    if name is None or not _FIELD_NAME_RE.fullmatch(name):
        raise ValueError(f"Schema field has invalid name: {schema}")
    if name == "_op":
        # Reserved for the append-only storage engine's internal op column
        # (docs/append-only-storage-design.md) -- never a real schema
        # field, so a schema field literally named "_op" can never collide
        # with it once a collection opts into "storage": "append".
        raise ValueError(f"Schema field name is reserved: {schema}._op")

    field: dict[str, Any] = {
        "name": name,
        "type": _optional_string(payload.get("type")) or "text",
        "required": bool(payload.get("required", False)),
    }

    metadata_keys = (
        "label",
        "description",
        "relation",
        "validation",
        "default",
        "enum",
        "computed",
        "read_only",
        "readonly",
        "readOnly",
        "ui",
        "layout",
        "permissions",
        "placeholder",
        "help",
        "store",
        # Conditional field visibility (Stage-6 extraction): a field may
        # declare `visible_when` = {field, equals|in} so the /form renderer
        # shows it only when another field on the record holds a given value
        # (e.g. product asset fields visible only when product_type ==
        # "asset"). Must survive normalization or install would strip it and
        # every field would always show. Whitelisted, not interpreted here --
        # same posture as the root-level `blocks`/`flow`/`views` keys.
        "visible_when",
        # Formula & rollup declarations on `type: computed` fields
        # (plan/formula-rollup-spec.md): `formula` is a tiny expression over
        # sibling fields, `rollup` aggregates a child collection. Interpreted
        # by object_records/_apply_computed_fields at write time; must survive
        # normalization or derived values silently never compute.
        "formula",
        "rollup",
    )
    for key in metadata_keys:
        if key in payload:
            field[key] = _json_compatible(payload[key], field_name=f"{schema}.{name}.{key}")
    if "transitions" in payload:
        field["transitions"] = _normalize_transitions(
            payload["transitions"], field_name=f"{schema}.{name}.transitions",
            field_type=field["type"],
        )
    if isinstance(field.get("validation"), dict):
        field["validation"] = _normalize_validation_declarations(
            field["validation"], field=field, schema=schema
        )
    relation = field.get("relation")
    if isinstance(relation, dict) and "requires" in relation:
        # What the HTTP writer must be allowed to do to the record the
        # pointer names (object_server._refuse_unreachable_relations). A
        # typo here would check nothing while reading as if it did.
        if relation["requires"] not in RELATION_REQUIRES:
            raise ValueError(
                f"Schema field {schema}.{name}: relation 'requires' must be one of "
                f"{', '.join(sorted(RELATION_REQUIRES))}"
            )
    if "subject" in payload:
        field["subject"] = _normalize_subject(payload["subject"], field=field, schema=schema)
    if "set_on_create" in payload:
        if _normalize_set_on_create(payload["set_on_create"], field=field, schema=schema):
            field["set_on_create"] = True

    return field


def _refuse_set_on_create_state_fields(
    fields: list[dict[str, Any]], locked_when: list[dict[str, Any]], *, schema: str
) -> None:
    """A field a ``locked_when`` rule reads in its ``when`` decides whether
    the record is frozen. With ``set_on_create`` whoever creates the record
    could create it already in the freezing state ("approved"), and the rule
    would then stop staff correcting it. Same posture as the refusal on a
    field with ``transitions``: a state starts at its ``default``."""
    opened = {field["name"] for field in fields if field.get("set_on_create") is True}
    for index, rule in enumerate(locked_when):
        for name in rule.get("when") or {}:
            if name in opened:
                raise ValueError(
                    f"Schema field {schema}.{name}: 'set_on_create' on a field that "
                    f"locked_when rule {index + 1} reads (when.{name}) would let a record be "
                    "created already locked; give the field a 'default' to start from instead"
                )


def _normalize_set_on_create(value: Any, *, field: dict[str, Any], schema: str) -> bool:
    """Validate a field's ``set_on_create`` declaration.

        {"name": "deposit_cents", "type": "integer", "required": true,
         "set_on_create": true,
         "permissions": {"edit": ["role:staff"], "default": "read"}}

    Whoever may create the record may set this field while creating it;
    afterwards the field's ``permissions`` decide who may change it, as
    they always did. It is not a second permission system: it lifts one
    answer of the existing one, `read`, to `edit`, for the create only
    (object_field_permissions.denied_write_fields). Without it the field
    could not be declared at all: field permissions apply to a create, so a
    customer could not enter a deposit that only staff may later change, and
    a `required` one deadlocked (must be sent, may not be sent).

    This key WIDENS what a caller may write, so it is strict on every load
    path, and anything that could be read two ways is refused:

    - not exactly true or false ("yes" would otherwise read as true);
    - on a computed or read-only field: nobody sends those, the server
      owns them;
    - on `id` or an owner field (`owner_id`, `user_id`, `created_by`, the
      names object_permissions.OWNER_KEYS reads): whose a record is belongs
      to the server (the owner stamp, `on_behalf`), never to a field flag;
    - on a field a root `locked_when` rule reads in its `when`
      (_refuse_set_on_create_state_fields, once the rules are known);
    - on a field with `transitions`: a state field would be created
      already in any state (an order born "paid"), walking round the moves
      the map declares. It starts at its `default`.
    - without `permissions` that make the field `read` for somebody: the
      key would change nothing, while its author believes the field is
      locked after the create. Nothing would be.

    A principal the permissions hide the field from still cannot set it.
    """
    where = f"Schema field {schema}.{field['name']}"
    if not isinstance(value, bool):
        raise ValueError(f"{where}: 'set_on_create' must be true or false, not {value!r}")
    if not value:
        return False
    if str(field.get("type") or "").lower() == "computed" or field.get("computed") or any(
        field.get(key) for key in ("read_only", "readonly", "readOnly")
    ):
        raise ValueError(
            f"{where}: 'set_on_create' on a computed or read-only field: nobody may send "
            "that field, on create or after"
        )
    if field["name"] == "id" or field["name"] in object_permissions.OWNER_KEYS:
        raise ValueError(
            f"{where}: 'set_on_create' cannot sit on {field['name']}: who owns a record "
            "is decided by the server and the permission rules (on_behalf), not by a field flag"
        )
    if "transitions" in field:
        raise ValueError(
            f"{where}: 'set_on_create' on a field with 'transitions' would let a record be "
            "created already in any state; give the field a 'default' to start from instead"
        )
    import object_field_permissions  # it imports this module, so not at the top

    levels = object_field_permissions.permission_levels(
        field.get("permissions"), field_name=f"{schema}.{field['name']}")
    if "read" not in levels:
        raise ValueError(
            f"{where}: 'set_on_create' needs 'permissions' that make the field read-only "
            "for whoever creates the record, and name who may change it afterwards, such as "
            '{"edit": ["role:staff"], "default": "read"}; without that the field is not '
            "locked after the create"
        )
    return True


# What a field says about the data subject a privacy export looks for
# (packages/app-privacy action_export_subject_data; docs/package-authoring.md,
# "Personal data: the subject export"): "email" -- this field holds the
# person's email address; "relation" -- this relation points at a record
# already proven to be theirs, so the row is theirs too.
SUBJECT_KINDS = frozenset({"email", "relation"})


def _normalize_subject(value: Any, *, field: dict[str, Any], schema: str) -> str:
    """Validate a field's ``subject`` declaration.

    Strict, like `relation.requires`: this decides what a subject access
    request returns, so a typo must fail at load rather than quietly leave a
    person's records out of the answer. ``relation`` needs a relation to
    follow (a bare string or ``{"collection": ...}``)."""
    where = f"Schema field {schema}.{field['name']}"
    if value not in SUBJECT_KINDS:
        raise ValueError(f"{where}: 'subject' must be one of {', '.join(sorted(SUBJECT_KINDS))}")
    if value == "relation":
        relation = field.get("relation")
        target = relation if isinstance(relation, str) else (
            relation.get("collection") if isinstance(relation, dict) else None)
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f"{where}: 'subject': 'relation' needs a relation to a collection")
    return value


# The actions a relation may require of its writer on the target record.
RELATION_REQUIRES = frozenset({"read", "update"})


_NUMERIC_FIELD_TYPES = frozenset({"int", "integer", "float", "number", "currency"})

# Bounds on a date. `validation.min` / `max` on a `date`, `datetime` or
# `timestamp` field are dates, written one of two ways and no other:
#
#   "2026-01-31"                a fixed day, YYYY-MM-DD
#   "today", "today+N", "today-N"   the day the write is made, moved N whole
#                               days (N is 1 to 9999, no spaces, lower case)
#
# "today" is the server clock's UTC date: no box has a timezone setting, and
# every other date the server stamps (`created_at`) is UTC already. A
# datetime value is compared by its UTC calendar day (a value with no offset
# is read as UTC), so a bound is always a whole day and "now", a time of day
# or a unit other than days is refused when the schema loads. Both bounds
# are inclusive: "after today" is "min": "today+1".
#
# A bound relative to today is asked only of a value the write CHANGES (every
# create; an update whose stored value differs). Yesterday's pickup date was
# in bounds when it was written, and an edit to another field of that order,
# or a form that sends the whole row back, must not be refused for it. A
# fixed bound is asked of every write, like a numeric one.
# (object_records._validate_date_bounds.)
DATE_FIELD_TYPES = frozenset({"date", "datetime", "timestamp"})
_DATE_BOUND_RE = re.compile(r"today(?:([+-])([1-9][0-9]{0,3}))?|[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_date_bound(value: Any) -> tuple[str, Any] | None:
    """A date field's `min` or `max`: ("today", days offset), ("date", the
    day), or None for anything that is not the grammar above."""
    if not isinstance(value, str) or _DATE_BOUND_RE.fullmatch(value) is None:
        return None
    if value.startswith("today"):
        if value == "today":
            return ("today", 0)
        return ("today", int(value[5:]))
    try:
        return ("date", date.fromisoformat(value))
    except ValueError:
        return None  # 2026-02-30


def _date_bound_refusal(key: str, value: Any) -> str:
    return (
        f"{key} on a date field must be a day such as \"2026-01-31\", or today, "
        f"today+N or today-N (whole days, UTC), not {value!r}"
    )


def _validation_number(value: Any, *, where: str, key: str) -> Decimal:
    """A bound as an exact Decimal: a JSON number or a numeric string, finite.
    A bool is refused (``True`` would load as the bound 1)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{where}: '{key}' must be a number")
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{where}: '{key}' must be a number") from None
    if not number.is_finite():
        raise ValueError(f"{where}: '{key}' must be a finite number")
    return number


def _normalize_validation_declarations(
    validation: dict[str, Any],
    *,
    field: dict[str, Any],
    schema: str,
) -> dict[str, Any]:
    """Check the declarations of a field's ``validation`` that are judged at
    load: ``exclusive_min`` / ``exclusive_max`` and ``required_when``. The older
    keys (``min``, ``pattern`` ...) are judged at write time and untouched.

    Strict, like `unique` and `locked_when`: these are gates, so a declaration
    that cannot be enforced is an error and never "no rule".

    - ``min`` / ``max`` on a date or datetime field are date bounds (see
      `parse_date_bound`): a fixed day or today, today+N, today-N. Anything
      else is refused, and so is a date bound on a field that is not a date.
      Two bounds of the same kind must leave at least one day.
    - ``exclusive_min`` / ``exclusive_max`` are numbers, on a numeric field
      (a text field would refuse every write with "must be a number"), and
      together with ``min`` / ``max`` they must leave at least one value.
    - ``required_when`` is ``{field: value | [values]}``, the shape
      `locked_when.when` uses: at least one field, each a string or a
      non-empty list of strings, never the field itself, never a computed or
      read-only field (nobody can supply one). Canonical form: values are
      always lists. That the named fields exist is checked once the whole
      field list is known (`_check_required_when_fields`).
    """
    name = field["name"]
    where = f"Schema field {schema}.{name} validation"
    result = dict(validation)

    on_a_date = str(field.get("type") or "text").lower() in DATE_FIELD_TYPES
    date_bounds: dict[str, tuple[str, Any]] = {}
    for key in ("min", "max"):
        if key not in validation:
            continue
        parsed = parse_date_bound(validation[key])
        if on_a_date:
            if parsed is None:
                raise ValueError(f"{where}: {_date_bound_refusal(key, validation[key])}")
            date_bounds[key] = parsed
        elif parsed is not None:
            # Read as a number it refused every write of the field.
            raise ValueError(
                f"{where}: '{key}' {validation[key]!r} is a date bound and needs a "
                "date or datetime field"
            )
    if len(date_bounds) == 2 and date_bounds["min"][0] == date_bounds["max"][0] and (
        date_bounds["min"][1] > date_bounds["max"][1]
    ):
        raise ValueError(f"{where}: the bounds leave no value that is allowed")

    bounds: dict[str, Decimal] = {}
    for key in ("min", "max", "exclusive_min", "exclusive_max"):
        if key not in validation or key in date_bounds:
            continue
        if key.startswith("exclusive_"):
            if str(field.get("type") or "text").lower() not in _NUMERIC_FIELD_TYPES:
                raise ValueError(
                    f"{where}: '{key}' needs a numeric field (integer, number or currency)"
                )
            bounds[key] = _validation_number(validation[key], where=where, key=key)
        else:
            try:
                number = Decimal(str(validation[key]).strip())
            except InvalidOperation:
                continue  # judged (and refused) at write time, as before
            if number.is_finite():
                bounds[key] = number
    if any(key.startswith("exclusive_") for key in bounds):
        lows = [(v, key.startswith("exclusive_")) for key, v in bounds.items() if "min" in key]
        highs = [(v, key.startswith("exclusive_")) for key, v in bounds.items() if "max" in key]
        for low, low_open in lows:
            for high, high_open in highs:
                if low > high or (low == high and (low_open or high_open)):
                    raise ValueError(f"{where}: the bounds leave no value that is allowed")

    if "required_when" in validation:
        when = validation["required_when"]
        if not isinstance(when, Mapping) or not when:
            raise ValueError(
                f'{where}: \'required_when\' must be like {{"status": ["matched"]}} '
                "and name at least one field"
            )
        if field.get("type") == "computed" or field.get("computed") or any(
            field.get(key) for key in ("read_only", "readonly", "readOnly")
        ):
            raise ValueError(
                f"{where}: 'required_when' on a computed or read-only field "
                "can never be satisfied"
            )
        canonical: dict[str, list[str]] = {}
        for other, wanted in when.items():
            if not isinstance(other, str) or not _FIELD_NAME_RE.fullmatch(other):
                raise ValueError(f"{where}: 'required_when' has an invalid field name: {other!r}")
            if other == name:
                raise ValueError(f"{where}: 'required_when' cannot depend on the field itself")
            values = [wanted] if isinstance(wanted, str) else wanted
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(item, str) for item in values)
            ):
                raise ValueError(
                    f"{where}: 'required_when.{other}' must be a string or a "
                    "non-empty list of strings"
                )
            canonical[other] = list(values)
        result["required_when"] = canonical
    return result


def _check_required_when_fields(fields: list[dict[str, Any]], *, schema: str) -> None:
    """A ``required_when`` that names a field the schema does not declare would
    load as a rule that never applies (a typo is the usual cause)."""
    declared = {field["name"] for field in fields}
    for field in fields:
        validation = field.get("validation")
        if not isinstance(validation, dict) or "required_when" not in validation:
            continue
        for other in validation["required_when"]:
            if other not in declared:
                raise ValueError(
                    f"Schema field {schema}.{field['name']} validation: "
                    f"'required_when' names '{other}', which is not a field of {schema}"
                )


def _canonical_state(value: str, field_type: str) -> str:
    """A state as storage keeps it (object_records._canonicalize_schema_values):
    a boolean field stores "true"/"false" whatever spelling was written, so
    its transitions map is read in that form too. Otherwise the text as is."""
    if str(field_type).lower() in ("bool", "boolean"):
        import object_records  # it imports this module, so not at the top

        lowered = value.lower()
        if lowered in object_records._TRUE_VALUES:
            return "true"
        if lowered in object_records._FALSE_VALUES:
            return "false"
    return value


def _normalize_transitions(value: Any, *, field_name: str,
                           field_type: str = "text") -> dict[str, list[Any]]:
    """Normalize a field's ``transitions`` map, validating the new guarded shape.

    Each current-value key maps to a list where an entry is either a plain
    string (allowed for any caller who may update the record) or an object
    ``{"to": "<value>", "when": {<field>: <$var or literal>, ...}}`` whose
    move is only allowed once a subject is available and every ``when``
    clause matches (see object_records._validate_field_transitions). An
    object entry may also carry ``"principal"`` (DRON A6), held here to the
    permission rules' grammar by object_permissions.check_principal_declaration
    (owner_fallback refused) and ANDed with ``when`` at the write. This
    only validates shape; the closed set of $-variables is resolved later,
    against the record and subject, by object_permissions.
    """
    if not isinstance(value, Mapping):
        raise ValueError(f"Schema field '{field_name}' must be an object")

    normalized: dict[str, list[Any]] = {}
    for from_value, entries in value.items():
        if not isinstance(from_value, str):
            raise ValueError(f"Schema field '{field_name}' keys must be strings")
        if not isinstance(entries, list):
            raise ValueError(f"Schema field '{field_name}[{from_value!r}]' must be a list")
        # DRON A6 review (LOW-1): states in their stored form, so "yes" and
        # "true" on a boolean are one move -- caught by the duplicate check
        # below -- and a write is matched against what it will store.
        written_key = from_value
        from_value = _canonical_state(from_value, field_type)
        if from_value in normalized:
            raise ValueError(
                f"Schema field '{field_name}' lists the state {from_value!r} twice "
                f"(as {written_key!r} and another spelling of the same stored value)")

        normalized_entries: list[Any] = []
        for entry in entries:
            if isinstance(entry, str):
                normalized_entries.append(_canonical_state(entry, field_type))
                continue
            if isinstance(entry, Mapping):
                to_value = entry.get("to")
                if not isinstance(to_value, str) or not to_value:
                    raise ValueError(
                        f"Schema field '{field_name}[{from_value!r}]' entry is missing a "
                        "string 'to' value"
                    )
                to_value = _canonical_state(to_value, field_type)
                normalized_entry: dict[str, Any] = {"to": to_value}
                if "when" in entry:
                    when = entry["when"]
                    if not isinstance(when, Mapping) or not when:
                        raise ValueError(
                            f"Schema field '{field_name}[{from_value!r}]' 'when' must be a "
                            "non-empty object"
                        )
                    normalized_when: dict[str, str] = {}
                    for when_key, when_value in when.items():
                        if not isinstance(when_key, str) or not when_key:
                            raise ValueError(
                                f"Schema field '{field_name}[{from_value!r}]' 'when' keys "
                                "must be non-empty strings"
                            )
                        if not isinstance(when_value, str) or not when_value:
                            raise ValueError(
                                f"Schema field '{field_name}[{from_value!r}]' 'when' values "
                                "must be non-empty strings"
                            )
                        normalized_when[when_key] = when_value
                    normalized_entry["when"] = normalized_when
                if "principal" in entry:
                    # DRON A6: who may make the move, in the permission
                    # rules' own grammar (one parser, never a fork of it).
                    try:
                        object_permissions.check_principal_declaration(
                            entry["principal"], owner_fallback=False)
                    except ValueError as exc:
                        raise ValueError(
                            f"Schema field '{field_name}[{from_value!r}]' move to {to_value!r}: "
                            f"{exc}") from None
                    normalized_entry["principal"] = entry["principal"]
                extra_keys = sorted(set(entry.keys()) - {"to", "when", "principal"})
                if extra_keys:
                    raise ValueError(
                        f"Schema field '{field_name}[{from_value!r}]' has unexpected keys: "
                        f"{extra_keys}"
                    )
                normalized_entries.append(normalized_entry)
                continue
            raise ValueError(
                f"Schema field '{field_name}[{from_value!r}]' entries must be strings or objects"
            )
        _refuse_ambiguous_principal_moves(normalized_entries, field_name=field_name,
                                          from_value=from_value)
        normalized[from_value] = normalized_entries

    return normalized


def _refuse_ambiguous_principal_moves(entries: list[Any], *, field_name: str,
                                      from_value: str) -> None:
    """Refuse a move listed more than once when any of its entries names a
    principal (DRON A6).

    THE QUESTION. Before A6 a move listed twice meant "either entry will
    do": the check takes the first entry whose `when` holds. With a
    principal that reading turns `{"to": "approved", "principal":
    "role:manager"}` beside a plain `"approved"` into no restriction at
    all, and beside another guarded entry into "the manager, or the owner"
    -- while the other reading ("every entry must hold") gives less. The
    owner's decision (note 5eb70adc) says a guard's principal is ANDed with
    its `when`; it says nothing about two entries for one move.

    THE ANSWER, until the owner picks one: refuse the declaration. It is
    the reading that gives the least access (nothing is granted by a
    declaration whose meaning is open), and the only reversible one:
    either reading can be allowed later without changing what any stored
    schema means. A move listed twice with no principal on any of its
    entries means what it meant before A6 (no shipped schema lists a move
    twice). One entry already says "this principal AND this condition"."""
    seen: dict[str, int] = {}
    principled: set[str] = set()
    for entry in entries:
        to_value = entry if isinstance(entry, str) else entry["to"]
        seen[to_value] = seen.get(to_value, 0) + 1
        if isinstance(entry, Mapping) and "principal" in entry:
            principled.add(to_value)
    for to_value in sorted(principled):
        if seen[to_value] > 1:
            raise ValueError(
                f"Schema field '{field_name}[{from_value!r}]' lists the move to {to_value!r} "
                f"{seen[to_value]} times and one of them names a principal; write the move "
                "once, with its principal and its when together (whether several guards on "
                "one move mean any of them or all of them is not decided, so DRON refuses it)")


def _schema_root(base_dir: Path) -> Path:
    return base_dir / SCHEMAS_DIR


def _schema_path(schema: str, base_dir: Path) -> Path:
    if not validate_schema_name(schema):
        raise InvalidSchemaNameError(f"Invalid schema name: {schema}")

    root = _schema_root(base_dir)
    path = root / f"{schema}.json"
    resolved_root = root.resolve(strict=False)
    resolved_path = path.resolve(strict=False)

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise InvalidSchemaNameError(f"Schema path escapes schema directory: {schema}") from exc

    return path


def _title_from_name(name: str) -> str:
    return name.replace("_", " ").title()


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Schema string fields must be strings")
    text = value.strip()
    return text or None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Schema version must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Schema version must be an integer") from exc
    if number < 1:
        raise ValueError("Schema version must be at least 1")
    return number


def _json_compatible(value: Any, *, field_name: str) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_json_compatible(item, field_name=field_name) for item in value]
    if isinstance(value, Mapping):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"Schema field '{field_name}' contains a non-string key")
            normalized[key] = _json_compatible(item, field_name=field_name)
        return normalized
    raise ValueError(f"Schema field '{field_name}' is not JSON-compatible")
