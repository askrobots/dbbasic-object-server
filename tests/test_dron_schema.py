"""DRON's JSON Schema and the loaders that read the same files must not drift.

DRON (Data Rules Object Notation) is the name for the declarations a package
makes: collection schemas, the manifest and permission rules. dron/*.schema.json
is its machine-readable definition (docs/dron.md). Two failures are possible:

  - a shipped file the schema refuses (the schema is wrong, or the file is), and
  - the schema and the loaders disagreeing about a declaration, so that an
    editor says "fine" to something the server refuses, or the reverse.

Both are caught here. Part 1 is a small validator for the subset of JSON
Schema 2020-12 the DRON files use, written with the standard library only (no
jsonschema package is installed or needed); it refuses a keyword it does not
implement, so a schema can never lean on something this file silently ignores.
Part 2 validates every shipped file. Part 3 feeds the same declarations to the
loader and to the schema and compares the answers. Every disagreement is
LISTED, with the reason one side is right, so a new disagreement fails the
test and a fixed one has to be taken off the list.
"""

from __future__ import annotations

import copy
import json
import re
import urllib.parse
from pathlib import Path

import pytest

import object_exchange
import object_packages
import object_permission_store
import object_permissions
import object_schemas

ROOT = Path(__file__).resolve().parents[1]
DRON_DIR = ROOT / "dron"
PACKAGES = ROOT / "packages"

COLLECTION_SCHEMA = "dron-collection.schema.json"
PACKAGE_SCHEMA = "dron-package.schema.json"
PERMISSIONS_SCHEMA = "dron-permissions.schema.json"
VIEW_SCHEMA = "dron-view.schema.json"
POLICY_SCHEMA = "dron-policy.schema.json"
DOCUMENT_SCHEMA = "dron-document.schema.json"
SCHEMA_FILES = (
    "dron-common.schema.json",
    COLLECTION_SCHEMA,
    PACKAGE_SCHEMA,
    PERMISSIONS_SCHEMA,
    VIEW_SCHEMA,
    POLICY_SCHEMA,
    DOCUMENT_SCHEMA,
)


# --------------------------------------------------------------------------
# Part 1: a small JSON Schema (2020-12 subset) validator
# --------------------------------------------------------------------------

ANNOTATIONS = frozenset({"$schema", "$comment", "title", "description", "examples", "default"})
# keyword -> how its value holds subschemas
SCHEMA_VALUED = frozenset({"additionalProperties", "propertyNames", "items", "not", "if", "then", "else"})
SCHEMA_MAP = frozenset({"properties", "$defs"})
SCHEMA_LIST = frozenset({"allOf", "anyOf", "oneOf"})
PLAIN = frozenset({
    "$ref", "type", "enum", "const", "required", "minProperties", "minItems",
    "uniqueItems", "minLength", "maxLength", "pattern", "minimum", "maximum", "format",
})
SUPPORTED = ANNOTATIONS | SCHEMA_VALUED | SCHEMA_MAP | SCHEMA_LIST | PLAIN


def _search(pattern: str, instance: str) -> bool:
    """JSON Schema's `pattern`: a search, read as ECMAScript reads it. Every
    pattern in the files is in the DRON dialect (a test below holds that), so
    it is given the dialect's meaning: `$` is the end of the text, not also
    the place before a final newline as in Python's `re`."""
    source = object_schemas.portable_pattern_source(pattern)
    return re.compile(source, re.ASCII).search(instance) is not None


class SchemaError(Exception):
    """The schema itself uses something this validator does not implement."""


class Validator:
    """Validate JSON data against the DRON schema files in one directory."""

    def __init__(self, directory: Path = DRON_DIR) -> None:
        self.directory = directory
        self._documents: dict[str, dict] = {}

    def document(self, name: str) -> dict:
        if name not in self._documents:
            self._documents[name] = json.loads((self.directory / name).read_text(encoding="utf-8"))
        return self._documents[name]

    def errors(self, instance, schema_file: str) -> list[str]:
        root = self.document(schema_file)
        return self._errors(instance, root, (schema_file, root), "$")

    # -- references --------------------------------------------------------

    def _resolve(self, ref: str, context: tuple[str, dict]):
        file_part, _, pointer = ref.partition("#")
        name, root = context
        if file_part:
            name = urllib.parse.unquote(file_part)
            root = self.document(name)
        node = root
        for token in [part for part in pointer.split("/") if part]:
            token = urllib.parse.unquote(token).replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or token not in node:
                raise SchemaError(f"unresolvable $ref {ref!r} in {context[0]}")
            node = node[token]
        return node, (name, root)

    # -- evaluation --------------------------------------------------------

    def _errors(self, instance, schema, context, path: str) -> list[str]:
        if schema is True:
            return []
        if schema is False:
            return [f"{path}: nothing is allowed here"]
        if not isinstance(schema, dict):
            raise SchemaError(f"a schema must be an object or boolean, got {schema!r}")
        unknown = set(schema) - SUPPORTED
        if unknown:
            raise SchemaError(f"unsupported keyword(s) {sorted(unknown)} in {context[0]}")

        errors: list[str] = []

        if "$ref" in schema:
            target, target_context = self._resolve(schema["$ref"], context)
            errors += self._errors(instance, target, target_context, path)

        if "type" in schema:
            wanted = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(_is_type(instance, name) for name in wanted):
                errors.append(f"{path}: expected {' or '.join(wanted)}, got {_type_name(instance)}")
                return errors  # the keywords below assume the type

        if "enum" in schema and not any(_equal(instance, option) for option in schema["enum"]):
            errors.append(f"{path}: {instance!r} is not one of {schema['enum']}")
        if "const" in schema and not _equal(instance, schema["const"]):
            errors.append(f"{path}: must be {schema['const']!r}")

        if isinstance(instance, str):
            if "minLength" in schema and len(instance) < schema["minLength"]:
                errors.append(f"{path}: shorter than {schema['minLength']} characters")
            if "maxLength" in schema and len(instance) > schema["maxLength"]:
                errors.append(f"{path}: longer than {schema['maxLength']} characters")
            if "pattern" in schema and not _search(schema["pattern"], instance):
                errors.append(f"{path}: {instance!r} does not match {schema['pattern']}")
            if schema.get("format") == "regex":
                # The schema names the dialect in words: DRON's (docs/dron.md).
                problem = object_schemas.pattern_problem(instance)
                if problem:
                    errors.append(f"{path}: not a DRON regular expression: {problem}")
            elif "format" in schema:
                raise SchemaError(f"unsupported format {schema['format']!r}")

        if _is_number(instance):
            if "minimum" in schema and instance < schema["minimum"]:
                errors.append(f"{path}: below the minimum {schema['minimum']}")
            if "maximum" in schema and instance > schema["maximum"]:
                errors.append(f"{path}: above the maximum {schema['maximum']}")

        if isinstance(instance, list):
            if "minItems" in schema and len(instance) < schema["minItems"]:
                errors.append(f"{path}: fewer than {schema['minItems']} items")
            if schema.get("uniqueItems"):
                for index, item in enumerate(instance):
                    if any(_equal(item, earlier) for earlier in instance[:index]):
                        errors.append(f"{path}: item {index} repeats an earlier item")
                        break
            if "items" in schema:
                for index, item in enumerate(instance):
                    errors += self._errors(item, schema["items"], context, f"{path}[{index}]")

        if isinstance(instance, dict):
            if "minProperties" in schema and len(instance) < schema["minProperties"]:
                errors.append(f"{path}: fewer than {schema['minProperties']} properties")
            for name in schema.get("required", []):
                if name not in instance:
                    errors.append(f"{path}: missing required property {name!r}")
            properties = schema.get("properties", {})
            for name, value in instance.items():
                if "propertyNames" in schema:
                    errors += self._errors(name, schema["propertyNames"], context, f"{path}.<{name}>")
                if name in properties:
                    errors += self._errors(value, properties[name], context, f"{path}.{name}")
                elif "additionalProperties" in schema:
                    extra = schema["additionalProperties"]
                    if extra is False:
                        errors.append(f"{path}: unknown property {name!r}")
                    else:
                        errors += self._errors(value, extra, context, f"{path}.{name}")

        for sub in schema.get("allOf", []):
            errors += self._errors(instance, sub, context, path)
        if "anyOf" in schema:
            if not any(not self._errors(instance, sub, context, path) for sub in schema["anyOf"]):
                errors.append(f"{path}: matches none of the allowed shapes")
        if "oneOf" in schema:
            matching = sum(1 for sub in schema["oneOf"] if not self._errors(instance, sub, context, path))
            if matching != 1:
                errors.append(f"{path}: must match exactly one allowed shape, matches {matching}")
        if "not" in schema and not self._errors(instance, schema["not"], context, path):
            errors.append(f"{path}: this value is not allowed")
        if "if" in schema:
            if not self._errors(instance, schema["if"], context, path):
                if "then" in schema:
                    errors += self._errors(instance, schema["then"], context, path)
            elif "else" in schema:
                errors += self._errors(instance, schema["else"], context, path)
        return errors


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_type(value, name: str) -> bool:
    if name == "string":
        return isinstance(value, str)
    if name == "number":
        return _is_number(value)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool) or (
            isinstance(value, float) and value.is_integer())
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    raise SchemaError(f"unknown type {name!r}")


def _type_name(value) -> str:
    for name in ("null", "boolean", "string", "integer", "number", "array", "object"):
        if _is_type(value, name):
            return name
    return type(value).__name__


def _equal(left, right) -> bool:
    """JSON equality: true is not 1, 1 is 1.0."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    return left == right


VALIDATOR = Validator()


def schema_errors(instance, schema_file: str) -> list[str]:
    return VALIDATOR.errors(instance, schema_file)


# --- the validator must itself be trustworthy -----------------------------

def _scratch(schema: dict, instance) -> list[str]:
    validator = Validator()
    validator._documents["scratch.json"] = schema
    return validator.errors(instance, "scratch.json")


@pytest.mark.parametrize("schema,instance,valid", [
    ({"type": "string"}, "a", True),
    ({"type": "string"}, 1, False),
    ({"type": "integer"}, True, False),
    ({"type": "integer"}, 3.0, True),
    ({"type": "number"}, True, False),
    ({"type": ["string", "null"]}, None, True),
    ({"enum": [1, "a"]}, True, False),
    ({"enum": [1, "a"]}, "a", True),
    ({"const": True}, 1, False),
    ({"required": ["a"]}, {}, False),
    ({"additionalProperties": False, "properties": {"a": {}}}, {"a": 1, "b": 2}, False),
    ({"additionalProperties": {"type": "integer"}}, {"a": "x"}, False),
    ({"propertyNames": {"pattern": "^[a-z]+$"}}, {"A": 1}, False),
    ({"items": {"type": "integer"}}, [1, "x"], False),
    ({"uniqueItems": True}, [1, True], True),
    ({"uniqueItems": True}, [1, 1.0], False),
    ({"minItems": 1}, [], False),
    ({"minProperties": 1}, {}, False),
    ({"pattern": "^a"}, "ba", False),
    ({"pattern": "a"}, "ba", True),
    ({"pattern": "^a$"}, "a\n", False),
    ({"pattern": "^[0-9]+$"}, "١٢", False),
    ({"minLength": 2}, "a", False),
    ({"minimum": 1}, 0, False),
    ({"anyOf": [{"type": "string"}, {"type": "integer"}]}, [], False),
    ({"oneOf": [{"type": "integer"}, {"type": "number"}]}, 1, False),
    ({"not": {"const": "x"}}, "x", False),
    ({"if": {"required": ["a"]}, "then": {"required": ["b"]}}, {"a": 1}, False),
    ({"if": {"required": ["a"]}, "then": {"required": ["b"]}}, {}, True),
    ({"if": {"required": ["a"]}, "else": {"required": ["b"]}}, {}, False),
    ({"allOf": [{"type": "object"}, {"required": ["a"]}]}, {}, False),
    ({"$ref": "#/$defs/n", "$defs": {"n": {"type": "integer"}}}, "x", False),
    ({"format": "regex"}, "(", False),
])
def test_the_mini_validator_decides_like_json_schema(schema, instance, valid):
    assert (not _scratch(schema, instance)) is valid


def test_the_mini_validator_refuses_a_keyword_it_does_not_implement():
    with pytest.raises(SchemaError):
        _scratch({"patternProperties": {"^a": {}}}, {"a": 1})


CONSTRAINT_ONLY = frozenset({"if", "then", "else", "not", "allOf"})


def _walk_schemas(node, trail="#", *, definitions_only=False):
    """Yield (location, schema) for every subschema reachable in a schema file.
    definitions_only skips the branches that only constrain (if/then/else, not,
    allOf): the keys inside them are not keys an author writes."""
    if not isinstance(node, dict):
        return
    yield trail, node
    for keyword in SCHEMA_VALUED:
        if definitions_only and keyword in CONSTRAINT_ONLY:
            continue
        if isinstance(node.get(keyword), dict):
            yield from _walk_schemas(node[keyword], f"{trail}/{keyword}", definitions_only=definitions_only)
    for keyword in SCHEMA_MAP:
        for name, sub in (node.get(keyword) or {}).items():
            yield from _walk_schemas(sub, f"{trail}/{keyword}/{name}", definitions_only=definitions_only)
    for keyword in SCHEMA_LIST:
        if definitions_only and keyword in CONSTRAINT_ONLY:
            continue
        for index, sub in enumerate(node.get(keyword) or []):
            yield from _walk_schemas(sub, f"{trail}/{keyword}/{index}", definitions_only=definitions_only)


@pytest.mark.parametrize("name", SCHEMA_FILES)
def test_each_dron_schema_uses_only_what_the_validator_implements_and_resolves(name):
    document = VALIDATOR.document(name)
    assert document["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    for location, node in _walk_schemas(document):
        unknown = set(node) - SUPPORTED
        assert not unknown, f"{name} {location} uses unsupported keyword(s) {sorted(unknown)}"
        if "$ref" in node:
            VALIDATOR._resolve(node["$ref"], (name, document))
        if "pattern" in node:
            assert object_schemas.pattern_problem(node["pattern"]) is None, f"{name} {location}"


@pytest.mark.parametrize("name", SCHEMA_FILES)
def test_each_dron_schema_is_titled_and_says_what_dron_is(name):
    document = VALIDATOR.document(name)
    assert document["title"].startswith("DRON")
    assert "Data Rules Object Notation" in document["description"]
    assert f"Notation) {object_packages.DRON_VERSION}." in document["description"] \
        or f"DRON {object_packages.DRON_VERSION}." in document["description"]


def _described(node, document_name):
    if "description" in node:
        return True
    if "$ref" in node:
        target, _ = VALIDATOR._resolve(node["$ref"], (document_name, VALIDATOR.document(document_name)))
        return _described(target, document_name) if "$ref" in target else "description" in target
    return False


@pytest.mark.parametrize("name", SCHEMA_FILES)
def test_every_key_a_dron_schema_defines_has_a_description_to_act_on(name):
    """A key with no description is a key an author has to guess at."""
    document = VALIDATOR.document(name)
    missing = []
    for location, node in _walk_schemas(document, definitions_only=True):
        for key, sub in (node.get("properties") or {}).items():
            if isinstance(sub, dict) and not _described(sub, name):
                missing.append(f"{location}/properties/{key}")
    assert not missing, f"keys with no description: {missing}"


# --------------------------------------------------------------------------
# Part 2: every shipped declaration validates
# --------------------------------------------------------------------------

def _shipped(pattern: str):
    return sorted(PACKAGES.glob(pattern))


def _ids(paths):
    return [str(path.relative_to(PACKAGES)) for path in paths]


# Shipped declarations the schema refuses TODAY, each with what is wrong. The
# test pins this list exactly: a new violation fails, and so does a fixed one
# still listed. It is empty, and should stay so: the package loader is being
# held to DRON, so a shipped file listed here would fail to install, and every
# deployed box reinstalls these packages on upgrade. The last two
# entries were dead keys the loader used to drop: denominations.json's
# `maxlength` (removed, not converted to validation.max_length, which would have
# started enforcing a length) and unit_prices.json's root `label`.
KNOWN_SHIPPED_DRIFT: dict[str, str] = {}


def _drift_for(relative: str, errors: list[str]) -> bool:
    expected = KNOWN_SHIPPED_DRIFT.get(relative)
    return bool(expected) and all(expected in error for error in errors)


def _check_shipped(path: Path, schema_file: str):
    relative = str(path.relative_to(PACKAGES))
    errors = schema_errors(json.loads(path.read_text(encoding="utf-8")), schema_file)
    if relative in KNOWN_SHIPPED_DRIFT:
        assert errors, f"{relative} now validates: take it off KNOWN_SHIPPED_DRIFT"
        assert _drift_for(relative, errors), f"{relative}: {errors}"
    else:
        assert not errors, f"{relative} is not valid DRON:\n  " + "\n  ".join(errors)


@pytest.mark.parametrize("path", _shipped("*/schemas/*.json"), ids=_ids(_shipped("*/schemas/*.json")))
def test_every_shipped_collection_schema_is_valid_dron(path):
    _check_shipped(path, COLLECTION_SCHEMA)


@pytest.mark.parametrize("path", _shipped("*/dbbasic-package.json"), ids=_ids(_shipped("*/dbbasic-package.json")))
def test_every_shipped_manifest_is_valid_dron(path):
    _check_shipped(path, PACKAGE_SCHEMA)


@pytest.mark.parametrize("path", _shipped("*/permissions/*.json"), ids=_ids(_shipped("*/permissions/*.json")))
def test_every_shipped_permission_file_is_valid_dron(path):
    _check_shipped(path, PERMISSIONS_SCHEMA)


# --- seeded view records and site routes (seed/views.tsv, seed/site_routes.tsv) ---
#
# Seed files are rows, not rules, so they have no schema of their own; what DRON
# describes is the JSON in a view's `blocks` column (dron/dron-view.schema.json)
# and the columns around it. The row checks live here, in Python, because a TSV
# row is a flat set of strings.

VIEW_COLUMNS = {"id", "title", "route", "layout", "blocks", "owner_id", "is_public", "pinned", "created_at"}
ROUTE_COLUMNS = {"id", "pattern", "object_id", "priority", "host"}


def _tsv_rows(path: Path) -> list[dict[str, str]]:
    import csv
    import io
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8")), delimiter="\t"))


def _view_rows():
    return [(path, row) for path in _shipped("*/seed/views.tsv") for row in _tsv_rows(path)]


def _view_row_problems(row: dict[str, str]) -> list[str]:
    """Everything wrong with one seeded views row, as the schema and the loaders see it."""
    import object_site_routes

    problems = []
    unknown = set(row) - VIEW_COLUMNS
    if unknown:
        problems.append(f"unknown column(s) {sorted(unknown)} (a column the views schema lacks is dropped)")
    if not (row.get("id") or "").strip():
        problems.append("no id")
    if not (row.get("title") or "").strip():
        problems.append("no title (the views schema requires one)")
    if (row.get("layout") or "single") not in ("single", "two_column", "grid"):
        problems.append(f"layout {row.get('layout')!r}")
    route = row.get("route") or ""
    if route and (not route.startswith("/") or not object_site_routes._parse_pattern(route)):
        problems.append(f"route {route!r} is not a site-route pattern")
    for column in ("is_public", "pinned"):
        if (row.get(column) or "false") not in ("true", "false"):
            problems.append(f"{column} {row.get(column)!r} is not true or false")
    try:
        blocks = json.loads(row.get("blocks") or "[]")
    except ValueError as exc:
        return problems + [f"blocks is not JSON: {exc}"]
    return problems + schema_errors(blocks, VIEW_SCHEMA)


@pytest.mark.parametrize("path,row", _view_rows(), ids=[f"{p.parent.parent.name}/{r['id']}" for p, r in _view_rows()])
def test_every_shipped_view_record_is_valid_dron(path, row):
    assert not _view_row_problems(row), f"{path.relative_to(PACKAGES)}: {row['id']}: {_view_row_problems(row)}"


def test_the_view_block_schema_refuses_what_the_renderer_would_only_draw_as_a_placeholder():
    ok = {"kind": "list", "collection": "notes", "search": True, "sort": "oldest", "where": {"direction": "inbound"}}
    assert not schema_errors([ok], VIEW_SCHEMA)
    for bad in (
        {"kind": "table", "collection": "notes"},                          # no such kind
        {"kind": "list"},                                                  # no collection
        {"kind": "list", "collection": "notes", "serach": True},           # a misspelt option
        {"kind": "list", "collection": "notes", "row_limit": "ten"},
        {"kind": "list", "collection": "notes", "sort_dir": "up"},
        {"kind": "related", "collection": "notes", "fk_field": "project_id"},   # no match
        {"kind": "aggregate", "collection": "lines", "sums": []},
        {"kind": "detail", "collection": "notes"},                          # no record_id
    ):
        assert schema_errors([bad], VIEW_SCHEMA), bad
    assert schema_errors({"kind": "list", "collection": "notes"}, VIEW_SCHEMA), "blocks is a list"


@pytest.mark.parametrize("path", _shipped("*/seed/site_routes.tsv"), ids=_ids(_shipped("*/seed/site_routes.tsv")))
def test_every_shipped_site_route_row_is_well_formed(path):
    import object_site_routes

    for row in _tsv_rows(path):
        assert not set(row) - ROUTE_COLUMNS, f"{row['id']}: unknown column(s) {sorted(set(row) - ROUTE_COLUMNS)}"
        assert (row.get("id") or "").strip(), row
        assert object_site_routes._parse_pattern(row["pattern"]), f"{row['id']}: pattern {row['pattern']!r}"
        assert (row.get("object_id") or "").strip(), f"{row['id']}: no object_id"
        assert (row.get("priority") or "0").lstrip("-").isdigit(), f"{row['id']}: priority {row.get('priority')!r}"


def test_shipped_drift_is_listed_only_for_files_that_exist():
    for relative in KNOWN_SHIPPED_DRIFT:
        assert (PACKAGES / relative).is_file(), relative


def test_the_manifests_name_the_files_the_package_really_ships():
    """The schema checks a path's shape; this checks it points at something."""
    problems = []
    for manifest in _shipped("*/dbbasic-package.json"):
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        for section in ("objects", "schemas", "permissions", "seed"):
            for entry in payload.get(section, []):
                if not (manifest.parent / entry["path"]).is_file():
                    problems.append(f"{manifest.parent.name}: {section} {entry['path']}")
    assert not problems, problems


# --------------------------------------------------------------------------
# Part 3: the loader and the schema, side by side
# --------------------------------------------------------------------------

def collection_loader_refuses(payload) -> str | None:
    """What the package installer does with a schema file (object_packages):
    hold it to DRON, then normalize it."""
    try:
        object_schemas.normalize_declaration("widgets", payload)
    except ValueError as exc:
        return str(exc)
    return None


def package_loader_refuses(payload, package_id: str = "widgets") -> str | None:
    try:
        object_packages._normalize_manifest(package_id, payload)
    except ValueError as exc:
        return str(exc)
    return None


def permissions_loader_refuses(payload) -> str | None:
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        (folder / "rules.json").write_text(json.dumps(payload), encoding="utf-8")
        try:
            object_packages._load_permission_fragment(folder, {"path": "rules.json"}, package_id="widgets")
        except (ValueError, RuntimeError) as exc:
            return str(exc)
    return None


KINDS = {
    "collection": (collection_loader_refuses, COLLECTION_SCHEMA),
    "package": (package_loader_refuses, PACKAGE_SCHEMA),
    "permissions": (permissions_loader_refuses, PERMISSIONS_SCHEMA),
}

# What both accept, from which the cases below are edited.
COLLECTION = {
    "name": "widgets",
    "title": "Widgets",
    "version": 1,
    "fields": [
        {"name": "id"},
        {"name": "status", "type": "enum", "enum": ["draft", "posted"]},
        {"name": "qty", "type": "integer"},
        {"name": "note", "type": "text"},
    ],
}
PACKAGE = {
    "id": "widgets",
    "name": "Widgets",
    "version": "0.1.0",
    "compatibility": {"dbbasic_object_server": ">=0.1.0"},
    "objects": [{"id": "site_widgets", "path": "objects/site/widgets.py"}],
    "schemas": [{"collection": "widgets", "path": "schemas/widgets.json"}],
    "permissions": [{"path": "permissions/rules.json"}],
    "seed": [{"collection": "widgets", "path": "seed/widgets.tsv"}],
}
PERMISSIONS = {
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "widgets", "row_filter": {"owner_id": "$user_id"}, "reason": "own rows"},
    ],
}
BASE = {"collection": COLLECTION, "package": PACKAGE, "permissions": PERMISSIONS}


def edit(kind: str, change):
    """The base declaration of a kind with `change(payload)` applied."""
    payload = copy.deepcopy(BASE[kind])
    result = change(payload)
    return payload if result is None else result


def set_field(index: int, **keys):
    def apply(payload):
        payload["fields"][index].update(keys)
    return apply


def add_field(**field):
    def apply(payload):
        payload["fields"].append(field)
    return apply


def put(path: str, value):
    """Set payload[a][b]... = value; a numeric part indexes a list."""
    def apply(payload):
        node = payload
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        last = parts[-1]
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value
    return apply


def drop(path: str):
    def apply(payload):
        node = payload
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        del node[parts[-1]]
    return apply


def several(*changes):
    def apply(payload):
        for change in changes:
            change(payload)
    return apply


# (id, kind, change, loader_accepts, schema_accepts)
# Cases where both sides give the same answer.
_REQUIRE = {"effect": "require", "principal": "registered", "actions": ["read", "update"], "collection": "widgets",
            "row_filter": {"account_id": "$account_id"}, "reason": "own account only"}

AGREE = [
    # --- accepted by both -------------------------------------------------
    ("collection: the base", "collection", lambda p: None, True, True),
    ("collection: a $schema pointer is tolerated", "collection", put("$schema", "../../dron/dron-collection.schema.json"), True, True),
    ("collection: the `collection` spelling of name", "collection", lambda p: {**{k: v for k, v in p.items() if k != "name"}, "collection": "widgets"}, True, True),
    ("collection: append storage", "collection", put("storage", "append"), True, True),
    ("collection: undeclared fields refused", "collection", put("additional_fields", "refuse"), True, True),
    ("collection: unique with scope, case and message", "collection",
     put("unique", [{"fields": ["note"], "scope": ["status"], "ignore_case": True, "message": "Already used."}]), True, True),
    ("collection: locked_when with an except list", "collection",
     put("locked_when", [{"when": {"status": ["posted"]}, "except": ["status", "note"], "allow_delete": True,
                          "message": "Posted entries are settled."}]), True, True),
    ("collection: locked_when with a fields list", "collection",
     put("locked_when", [{"when": {"status": "posted"}, "fields": ["note", "qty"], "message": "Posted notes are settled."}]), True, True),
    ("collection: locked_checks with every key", "collection",
     put("locked_checks", [{"name": "ceiling", "object": "hook_widgets", "function": "LOCKED_CHECK",
                            "reads": ["gadgets"], "lock": "ledger",
                            "on": {"create": True, "update": ["qty"], "delete": False}}]), True, True),
    ("collection: guarded transitions", "collection",
     set_field(1, default="draft", transitions={"draft": ["posted", {"to": "draft", "when": {"owner_id": "$user_id"}}], "posted": []}), True, True),
    ("collection: strict bound on a number", "collection", set_field(2, validation={"exclusive_min": 0, "max": 100}), True, True),
    ("collection: required_when naming another field", "collection",
     set_field(3, validation={"required_when": {"status": ["posted"]}}), True, True),
    ("collection: a rollup", "collection",
     add_field(name="total", type="computed",
               rollup={"collection": "gadgets", "fk_field": "widget_id", "op": "sum", "field": "cents", "where": {"status": "ok"}}), True, True),
    ("collection: a count rollup needs no field", "collection",
     add_field(name="n", type="computed", rollup={"collection": "gadgets", "fk_field": "widget_id", "op": "count"}), True, True),
    ("collection: a formula", "collection", add_field(name="both", type="computed", formula="note + \" \" + note"), True, True),
    ("collection: field permissions", "collection",
     set_field(3, permissions={"owner": "read", "role:moderator": "edit", "default": "hidden"}), True, True),
    ("collection: views, forms, search, capabilities", "collection",
     lambda p: p.update(views={"list_mode": "board", "list_fields": ["status"], "board": {"group_field": "status"},
                              "related": [{"collection": "gadgets", "fk_field": "widget_id"}]},
                       forms={"default": {"fields": ["note"]}}, search={"fields": ["note"]},
                       capabilities={"comments": True}, hooks={"before_write": "hook_widgets"}), True, True),
    ("package: the base", "package", lambda p: None, True, True),
    ("package: a $schema pointer is tolerated", "package", put("$schema", "../../dron/dron-package.schema.json"), True, True),
    ("package: dependencies as ids and objects", "package", put("dependencies", ["app-nav", {"id": "app-views", "version": ">=1"}]), True, True),
    ("package: a schedule", "package",
     put("schedules", [{"id": "nightly", "object_id": "system_widgets", "schedule": "10 6 * * *", "method": "POST", "payload": {"a": 1}}]), True, True),
    ("package: a one-time schedule", "package",
     put("schedules", [{"id": "once", "object_id": "system_widgets", "type": "onetime", "schedule": "2030-01-01T00:00:00Z"}]), True, True),
    ("package: a nav entry", "package",
     put("nav", [{"id": "widgets", "label": "Widgets", "path": "/widgets", "blurb": "Widgets.", "surface": "public", "group": "Work", "order": 5}]), True, True),
    ("package: a declared attention count with detail", "package",
     put("attention", [{"id": "to_post", "collection": "widgets", "where": {"status": "draft", "created_at": {"op": "older_than_days", "value": {"setting": "a.b", "default": 3}}},
                       "detail": [{"op": "count", "text": "{value} old"}, {"op": "sum", "field": "qty", "format": "cents", "text": "{value} owed", "show_zero": True}],
                       "label": "Widgets to post", "path": "/widgets", "nav_id": "widgets", "group": "Work", "severity": "warning"}]), True, True),
    ("package: a code provider attention count", "package",
     put("attention", [{"id": "to_pick", "object_id": "system_pick", "reads": ["orders"], "label": "To pick", "path": "/orders"}]), True, True),
    ("package: nav_optional", "package", put("nav_optional", True), True, True),
    ("package: a connector", "package", put("connectors", [{"collection": "widgets", "module": "objects/x.py", "entry": "reconcile"}]), True, True),
    ("permissions: the base", "permissions", lambda p: None, True, True),
    ("permissions: a deny with a range filter and a retracted rule", "permissions",
     lambda p: p.update(retracted=[{"effect": "allow", "principal": "public", "actions": ["read"], "collection": "widgets", "reason": "withdrawn"}],
                        rules=[{"effect": "deny", "principal": "role:x", "actions": ["delete", "update"], "collection": "widgets",
                                "row_filter": {"status": {"op": "in", "value": ["posted"]},
                                               "created_at": [{"op": "gte", "value": "2026-01-01"}, {"op": "lt", "value": "2027-01-01"}]},
                                "fields": ["id"], "denied_fields": ["note"], "valid_from": "2026-01-01T00:00:00Z", "expires_at": "2027-01-01", "reason": "x"}]), True, True),
    ("permissions: owner_fallback deny", "permissions",
     put("rules", [{"effect": "deny", "principal": "owner_fallback", "actions": ["update", "delete"], "collection": "widgets", "reason": "ledger"}]), True, True),
    ("permissions: an object rule with a wildcard", "permissions",
     put("rules", [{"effect": "allow", "principal": "user:42", "actions": ["*"], "object_id": "site_widgets", "reason": "x"}]), True, True),
    ("permissions: set-valued variables", "permissions",
     put("rules.0.row_filter", {"project_id": "$accessible_projects", "id": {"op": "in", "value": "$shared_records"}}), True, True),
    # DRON 0.3: the restrictive effect (docs/dron.md, "Versioning").
    ("permissions: a require rule", "permissions", put("rules", [_REQUIRE]), True, True),
    ("permissions: a require rule with a window and on_behalf false", "permissions",
     put("rules", [{**_REQUIRE, "expires_at": "2027-01-01", "on_behalf": False}]), True, True),
    ("permissions: a require for the owner", "permissions", put("rules", [{**_REQUIRE, "principal": "owner"}]), True, True),
    ("permissions: a require with no row_filter", "permissions",
     put("rules", [{k: v for k, v in _REQUIRE.items() if k != "row_filter"}]), False, False),
    ("permissions: a require with an empty row_filter", "permissions", put("rules", [{**_REQUIRE, "row_filter": {}}]), False, False),
    ("permissions: a require with no collection", "permissions",
     put("rules", [{k: v for k, v in _REQUIRE.items() if k != "collection"}]), False, False),
    ("permissions: a require on an object", "permissions", put("rules", [{**_REQUIRE, "object_id": "site_widgets"}]), False, False),
    ("permissions: a require with fields", "permissions", put("rules", [{**_REQUIRE, "fields": ["id"]}]), False, False),
    ("permissions: a require with denied_fields", "permissions", put("rules", [{**_REQUIRE, "denied_fields": ["id"]}]), False, False),
    ("permissions: a require on behalf of others", "permissions", put("rules", [{**_REQUIRE, "on_behalf": True}]), False, False),
    ("permissions: a require for the owner_fallback marker", "permissions",
     put("rules", [{**_REQUIRE, "principal": "owner_fallback"}]), False, False),
    ("permissions: a require in capitals", "permissions", put("rules", [{**_REQUIRE, "effect": "REQUIRE"}]), False, False),
    # --- refused by both -------------------------------------------------
    ("collection: not an object", "collection", lambda p: [], False, False),
    ("collection: name does not match... a bad name", "collection", put("name", "bad name"), False, False),
    ("collection: fields not a list", "collection", put("fields", {}), False, False),
    ("collection: title not a string", "collection", put("title", 5), False, False),
    ("collection: version 0", "collection", put("version", 0), False, False),
    ("collection: version true", "collection", put("version", True), False, False),
    ("collection: unknown storage", "collection", put("storage", "wal"), False, False),
    ("collection: unknown additional_fields", "collection", put("additional_fields", "refused"), False, False),
    ("collection: a field with a bad name", "collection", add_field(name="1abc"), False, False),
    ("collection: the reserved field _op", "collection", add_field(name="_op"), False, False),
    ("collection: a field with no name", "collection", add_field(type="text"), False, False),
    ("collection: unique as bare names", "collection", put("unique", ["note"]), False, False),
    ("collection: unique with a misspelt key", "collection", put("unique", [{"fields": ["note"], "ignore_cas": True}]), False, False),
    ("collection: unique naming no field", "collection", put("unique", [{"fields": []}]), False, False),
    ("collection: unique on id", "collection", put("unique", [{"fields": ["id"]}]), False, False),
    ("collection: unique ignore_case not a bool", "collection", put("unique", [{"fields": ["note"], "ignore_case": "yes"}]), False, False),
    ("collection: unique with a blank message", "collection", put("unique", [{"fields": ["note"], "message": "  "}]), False, False),
    ("collection: locked_when with an unknown key", "collection", put("locked_when", [{"when": {"status": "posted"}, "unless": []}]), False, False),
    ("collection: locked_when with an empty when", "collection", put("locked_when", [{"when": {}}]), False, False),
    ("collection: locked_when with a number in when", "collection", put("locked_when", [{"when": {"status": 3}}]), False, False),
    ("collection: locked_when with an empty list in when", "collection", put("locked_when", [{"when": {"status": []}}]), False, False),
    ("collection: locked_when with both except and fields", "collection",
     put("locked_when", [{"when": {"status": "posted"}, "except": ["status"], "fields": ["note"]}]), False, False),
    ("collection: locked_when with an empty fields list", "collection", put("locked_when", [{"when": {"status": "posted"}, "fields": []}]), False, False),
    ("collection: locked_when with fields not a list", "collection", put("locked_when", [{"when": {"status": "posted"}, "fields": "note"}]), False, False),
    ("collection: locked_when allow_delete a string", "collection", put("locked_when", [{"when": {"status": "x"}, "allow_delete": "yes"}]), False, False),
    ("collection: locked_checks with no object", "collection", put("locked_checks", [{"reads": ["gadgets"]}]), False, False),
    ("collection: locked_checks calling POST", "collection", put("locked_checks", [{"object": "hook_x", "function": "post"}]), False, False),
    ("collection: locked_checks with an unknown key", "collection", put("locked_checks", [{"object": "hook_x", "when": 1}]), False, False),
    ("collection: locked_checks with an unknown on key", "collection", put("locked_checks", [{"object": "hook_x", "on": {"read": True}}]), False, False),
    ("collection: locked_checks selecting no write", "collection",
     put("locked_checks", [{"object": "hook_x", "on": {"create": False, "update": False, "delete": False}}]), False, False),
    ("collection: locked_checks with an empty update list", "collection", put("locked_checks", [{"object": "hook_x", "on": {"update": []}}]), False, False),
    ("collection: locked_checks with an upper-case lock", "collection", put("locked_checks", [{"object": "hook_x", "lock": "Ledger"}]), False, False),
    ("collection: a transition entry with no to", "collection", set_field(1, transitions={"draft": [{"when": {"a": "b"}}]}), False, False),
    ("collection: a transition entry with an extra key", "collection", set_field(1, transitions={"draft": [{"to": "posted", "also": 1}]}), False, False),
    ("collection: a transition guard with a number", "collection", set_field(1, transitions={"draft": [{"to": "posted", "when": {"a": 1}}]}), False, False),
    ("collection: an empty transition guard", "collection", set_field(1, transitions={"draft": [{"to": "posted", "when": {}}]}), False, False),
    ("collection: transitions not a map", "collection", set_field(1, transitions=["a"]), False, False),
    ("collection: an exclusive bound on a text field", "collection", set_field(3, validation={"exclusive_min": 0}), False, False),
    ("collection: an exclusive bound that is not a number", "collection", set_field(2, validation={"exclusive_min": "abc"}), False, False),
    ("collection: required_when empty", "collection", set_field(3, validation={"required_when": {}}), False, False),
    ("collection: required_when with a number", "collection", set_field(3, validation={"required_when": {"status": 1}}), False, False),
    ("collection: required_when on a read-only field", "collection",
     set_field(3, read_only=True, validation={"required_when": {"status": "posted"}}), False, False),
    ("collection: required_when on a computed field", "collection",
     add_field(name="c", type="computed", validation={"required_when": {"status": "posted"}}), False, False),
    # Once SCHEMA_STRICTER: the package loader now runs
    # object_schemas.check_declaration before normalizing, so a key DRON does
    # not define (a typo, a dead key, an engine-only synonym) refuses the install.
    ("collection: a key the loader drops", "collection", put("colour", "red"), False, False),
    ("collection: a field key the loader drops", "collection", set_field(3, maxlength=10), False, False),
    ("collection: the regex alias", "collection", set_field(3, validation={"regex": "a+"}), False, False),
    ("collection: the required alias in validation", "collection", set_field(3, validation={"required": True}), False, False),
    ("collection: the readonly alias", "collection", set_field(3, readonly=True), False, False),
    ("collection: the computed flag", "collection", set_field(3, computed=True), False, False),
    ("collection: a views key that does nothing", "collection", put("views", {"columns": ["note"]}), False, False),
    # Once SCHEMA_STRICTER: a value of the wrong type is refused, not coerced.
    ("collection: required given as a string", "collection", set_field(3, required="no"), False, False),
    ("collection: a version given as a string", "collection", put("version", "3"), False, False),
    # Once SCHEMA_STRICTER: DRON spells each type, enum and choice one way; the
    # package loader refuses another spelling (with DRON's) and an unknown type.
    ("collection: an unknown field type", "collection", set_field(3, type="money"), False, False),
    ("collection: a field type in capitals", "collection", set_field(3, type="INTEGER"), False, False),
    ("collection: enum as {values: [...]}", "collection", set_field(1, enum={"values": ["a"]}), False, False),
    # Once SCHEMA_STRICTER: a guard's $-variable is held to the closed set, as a
    # rule's is, and a capability to true or false.
    ("collection: a guard variable that is not one", "collection",
     set_field(1, transitions={"draft": [{"to": "posted", "when": {"owner_id": "$userid"}}]}), False, False),
    ("collection: a capability that is not a bool", "collection", put("capabilities", {"comments": "yes"}), False, False),
    # Once SCHEMA_STRICTER: a bound is a number, or text that reads as one.
    ("collection: a min that is not a number", "collection", set_field(2, validation={"min": "abc"}), False, False),
    ("collection: a max that is not a number", "collection", set_field(2, validation={"max": "ten"}), False, False),
    ("collection: a min that is a boolean", "collection", set_field(2, validation={"min": True}), False, False),
    ("collection: a min that is empty text", "collection", set_field(2, validation={"min": ""}), False, False),
    ("collection: a min written as text", "collection", set_field(2, validation={"min": " 5 ", "max": "1e3"}), True, True),
    # Once SCHEMA_STRICTER: a field's access level is one of the three DRON defines.
    ("collection: an unknown permission level", "collection", set_field(3, permissions={"default": "maybe"}), False, False),
    ("collection: a permission level the engine reads as a synonym", "collection", set_field(3, permissions={"owner": "readonly"}), False, False),
    ("collection: a role's level that is not one", "collection", set_field(3, permissions={"roles": {"sales": "none"}}), False, False),
    ("collection: a bare permission level that is not one", "collection", set_field(3, permissions="maybe"), False, False),
    ("collection: a permission level as an object", "collection", set_field(3, permissions={"owner": {"access": "edit"}}), False, False),
    ("collection: permissions as a list", "collection", set_field(3, permissions=["edit"]), False, False),
    ("collection: a bare permission level", "collection", set_field(3, permissions="hidden"), True, True),
    ("collection: a level mapped to its principals", "collection",
     set_field(3, permissions={"edit": ["role:admin"], "hidden": ["public"]}), True, True),
    # Once SCHEMA_STRICTER: a relation names the collection its ids must exist in.
    ("collection: a relation object with no collection", "collection", set_field(1, relation={"display_field": "name"}), False, False),
    ("collection: a relation to a name that is not one", "collection", set_field(1, relation="bad name!"), False, False),
    ("collection: a relation as a list", "collection", set_field(1, relation=["gadgets"]), False, False),
    ("collection: a relation as a bare name", "collection", set_field(1, relation="gadgets"), True, True),
    # Once SCHEMA_STRICTER: a formula (or rollup) belongs to a computed field.
    ("collection: a formula on a field that is not computed", "collection", set_field(3, formula="qty + 1"), False, False),
    ("collection: a rollup on a field that is not computed", "collection",
     set_field(3, rollup={"collection": "gadgets", "fk_field": "w", "op": "count"}), False, False),
    # Once SCHEMA_STRICTER: a rollup the engine could never compute.
    ("collection: a sum rollup with no field", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "fk_field": "w", "op": "sum"}), False, False),
    ("collection: a rollup op that is not one", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "fk_field": "w", "op": "median", "field": "c"}), False, False),
    ("collection: a rollup op in capitals", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "fk_field": "w", "op": "SUM", "field": "c"}), False, False),
    ("collection: a rollup with no op", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "fk_field": "w", "field": "c"}), False, False),
    ("collection: a rollup with no collection", "collection",
     add_field(name="t", type="computed", rollup={"fk_field": "w", "op": "count"}), False, False),
    ("collection: a rollup with no fk_field", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "op": "count"}), False, False),
    ("collection: a rollup that is not an object", "collection", add_field(name="t", type="computed", rollup="gadgets"), False, False),
    # Once SCHEMA_STRICTER: a hook is named by an object id.
    ("collection: a hook name that is not an object id", "collection", put("hooks", {"before_write": "bad name!"}), False, False),
    ("collection: a hook name with a path in it", "collection", put("hooks", {"before_write": "hooks/widgets.py"}), False, False),
    ("collection: a hook name that is not text", "collection", put("hooks", {"before_write": ["hook_widgets"]}), False, False),
    ("collection: an empty hook name", "collection", put("hooks", {"before_write": ""}), False, False),
    # Once SCHEMA_STRICTER: a list mode is one of the six DRON defines.
    ("collection: a list_mode that is not one", "collection", put("views", {"list_mode": "grid"}), False, False),
    ("collection: a list_mode in capitals", "collection", put("views", {"list_mode": "Table"}), False, False),
    ("collection: a list_mode that is not text", "collection", put("views", {"list_mode": ["table"]}), False, False),
    ("collection: a list_mode that is defined", "collection", put("views", {"list_mode": "feed"}), True, True),
    # Once SCHEMA_STRICTER: every section is the shape DRON gives it (an object, a list of field names, a field name).
    ("collection: hooks as text", "collection", put("hooks", "hook_widgets"), False, False),
    ("collection: hooks as a list", "collection", put("hooks", ["hook_widgets"]), False, False),
    ("collection: views as text", "collection", put("views", "table"), False, False),
    ("collection: views as a list", "collection", put("views", []), False, False),
    ("collection: search as text", "collection", put("search", "title"), False, False),
    ("collection: search as a list", "collection", put("search", ["note"]), False, False),
    ("collection: capabilities as a list", "collection", put("capabilities", ["comments"]), False, False),
    ("collection: capabilities as text", "collection", put("capabilities", "comments"), False, False),
    ("collection: ui as text", "collection", put("ui", "compact"), False, False),
    ("collection: ui as a list", "collection", put("ui", []), False, False),
    ("collection: blocks as text", "collection", put("blocks", "feed"), False, False),
    ("collection: forms as text", "collection", put("forms", "default"), False, False),
    ("collection: flow as a list", "collection", put("flow", []), False, False),
    ("collection: layout as text", "collection", put("layout", "wide"), False, False),
    ("collection: table as a list", "collection", put("table", []), False, False),
    ("collection: diagram as text", "collection", put("diagram", "er"), False, False),
    ("collection: validation as a list", "collection", put("validation", []), False, False),
    ("collection: permissions as a list", "collection", put("permissions", []), False, False),
    ("collection: description as a list", "collection", put("description", ["a"]), False, False),
    ("collection: title as null", "collection", put("title", None), False, False),
    ("collection: ui as an object", "collection", put("ui", {"icon": "box"}), True, True),
    ("collection: search.fields as text", "collection", put("search", {"fields": "note"}), False, False),
    ("collection: search.fields empty", "collection", put("search", {"fields": []}), False, False),
    ("collection: search.fields with a bad name", "collection", put("search", {"fields": ["a b"]}), False, False),
    ("collection: search.fields with a number", "collection", put("search", {"fields": [3]}), False, False),
    ("collection: search.result_fields as text", "collection", put("search", {"fields": ["note"], "result_fields": "id"}), False, False),
    ("collection: search with names", "collection", put("search", {"fields": ["note"], "result_fields": ["id", "status"]}), True, True),
    ("collection: views.list_fields as text", "collection", put("views", {"list_fields": "note"}), False, False),
    ("collection: views.list_fields as an object", "collection", put("views", {"list_fields": {"a": 1}}), False, False),
    ("collection: views.list_fields with a bad name", "collection", put("views", {"list_fields": ["a b"]}), False, False),
    ("collection: views.detail_fields as text", "collection", put("views", {"detail_fields": "note"}), False, False),
    ("collection: views.filter_fields as text", "collection", put("views", {"filter_fields": "status"}), False, False),
    ("collection: views.board as text", "collection", put("views", {"board": "status"}), False, False),
    ("collection: views.board group_field not a name", "collection", put("views", {"board": {"group_field": "a b"}}), False, False),
    ("collection: views.tree as a list", "collection", put("views", {"tree": []}), False, False),
    ("collection: views.tree parent_field not text", "collection", put("views", {"tree": {"parent_field": 5}}), False, False),
    ("collection: views.calendar as text", "collection", put("views", {"calendar": "when"}), False, False),
    ("collection: views.calendar date_field empty", "collection", put("views", {"calendar": {"date_field": ""}}), False, False),
    ("collection: views.related as text", "collection", put("views", {"related": "gadgets"}), False, False),
    ("collection: views.related entry as text", "collection", put("views", {"related": ["gadgets"]}), False, False),
    ("collection: views.related with no fk_field", "collection", put("views", {"related": [{"collection": "gadgets"}]}), False, False),
    ("collection: views.related with no collection", "collection", put("views", {"related": [{"fk_field": "w"}]}), False, False),
    ("collection: views.related collection not a name", "collection", put("views", {"related": [{"collection": "bad name", "fk_field": "w"}]}), False, False),
    ("collection: views.related fk_field not a name", "collection", put("views", {"related": [{"collection": "gadgets", "fk_field": "a b"}]}), False, False),
    ("collection: views with every list and object", "collection", put("views", {"list_mode": "board", "list_fields": ["note"], "detail_fields": ["note"], "filter_fields": ["status"], "board": {"group_field": "status"}, "tree": {"parent_field": "note"}, "calendar": {"date_field": "note"}, "related": [{"collection": "gadgets", "fk_field": "w"}]}), True, True),
    ("collection: blocks.feed as text", "collection", put("blocks", {"feed": "x"}), False, False),
    ("collection: blocks.feed with no time_field", "collection", put("blocks", {"feed": {"owner_field": "note"}}), False, False),
    ("collection: blocks.feed with no owner_field", "collection", put("blocks", {"feed": {"time_field": "note"}}), False, False),
    ("collection: blocks.feed owner_field not a name", "collection", put("blocks", {"feed": {"owner_field": "a b", "time_field": "note"}}), False, False),
    ("collection: blocks.feed summary_fields as text", "collection", put("blocks", {"feed": {"owner_field": "note", "time_field": "note", "summary_fields": "note"}}), False, False),
    ("collection: blocks.feed visibility_true_value a number", "collection", put("blocks", {"feed": {"owner_field": "note", "time_field": "note", "visibility_true_value": 1}}), False, False),
    ("collection: blocks.feed link_field not a name", "collection", put("blocks", {"feed": {"owner_field": "note", "time_field": "note", "link_field": ""}}), False, False),
    ("collection: blocks.feed complete", "collection", put("blocks", {"feed": {"owner_field": "note", "time_field": "note", "visibility_field": "status", "visibility_true_value": "posted", "summary_fields": ["note"], "link_field": "note"}}), True, True),
    ("collection: a form as text", "collection", put("forms", {"default": "x"}), False, False),
    ("collection: a form with fields as text", "collection", put("forms", {"default": {"fields": "note"}}), False, False),
    ("collection: a form with a bad field name", "collection", put("forms", {"default": {"fields": ["a b"]}}), False, False),
    ("collection: a form with fields", "collection", put("forms", {"default": {"fields": ["note", "qty"]}}), True, True),
    # Once SCHEMA_STRICTER: the plain values of a field are the kind DRON gives them.
    ("collection: a label that is a number", "collection", set_field(3, label=5), False, False),
    ("collection: a label that is a list", "collection", set_field(3, label=["Note"]), False, False),
    ("collection: a label that is null", "collection", set_field(3, label=None), False, False),
    ("collection: a help that is a number", "collection", set_field(3, help=1), False, False),
    ("collection: a placeholder that is a list", "collection", set_field(3, placeholder=["x"]), False, False),
    ("collection: a field description that is an object", "collection", set_field(3, description={"a": 1}), False, False),
    ("collection: a text label, help, placeholder and description", "collection", set_field(3, label="Note", help="h", placeholder="p", description="d"), True, True),
    ("collection: a default that is a list", "collection", set_field(3, default=["a"]), False, False),
    ("collection: a default that is an object", "collection", set_field(3, default={"a": 1}), False, False),
    ("collection: a default of each scalar kind", "collection", set_field(3, default="x"), True, True),
    ("collection: a null default", "collection", set_field(3, default=None), True, True),
    ("collection: a numeric default", "collection", set_field(2, default=3), True, True),
    ("collection: a field ui that is text", "collection", set_field(3, ui="wide"), False, False),
    ("collection: a field layout that is a list", "collection", set_field(3, layout=[]), False, False),
    ("collection: a field ui object", "collection", set_field(3, ui={"rows": 4}, layout={"width": "half"}), True, True),
    ("collection: a field validation that is text", "collection", set_field(3, validation="required"), False, False),
    ("collection: a field validation that is a list", "collection", set_field(3, validation=[]), False, False),
    ("collection: a field validation that is null", "collection", set_field(3, validation=None), False, False),
    ("collection: a visible_when with no field", "collection", set_field(3, visible_when={"equals": "x"}), False, False),
    ("collection: a visible_when that is text", "collection", set_field(3, visible_when="status"), False, False),
    ("collection: a visible_when field that is not a name", "collection", set_field(3, visible_when={"field": "a b", "equals": "x"}), False, False),
    ("collection: a visible_when equals that is a number", "collection", set_field(3, visible_when={"field": "status", "equals": 1}), False, False),
    ("collection: a visible_when in that is text", "collection", set_field(3, visible_when={"field": "status", "in": "draft"}), False, False),
    ("collection: a visible_when in with a number", "collection", set_field(3, visible_when={"field": "status", "in": ["draft", 2]}), False, False),
    ("collection: a visible_when equals", "collection", set_field(3, visible_when={"field": "status", "equals": "posted"}), True, True),
    ("collection: a visible_when in", "collection", set_field(3, visible_when={"field": "status", "in": ["draft", "posted"]}), True, True),
    ("collection: an empty enum", "collection", set_field(1, enum=[]), False, False),
    ("collection: an enum with a list in it", "collection", set_field(1, enum=["draft", ["posted"]]), False, False),
    ("collection: an enum with null in it", "collection", set_field(1, enum=["draft", None]), False, False),
    ("collection: an enum with an object in it", "collection", set_field(1, enum=["draft", {"a": 1}]), False, False),
    ("collection: an enum with a repeated value", "collection", set_field(1, enum=["draft", "draft"]), False, False),
    ("collection: an enum of numbers and booleans", "collection", set_field(1, enum=["draft", 2, True]), True, True),
    ("collection: a subject that is not email or relation", "collection", set_field(3, subject="phone"), False, False),
    ("collection: a subject of email", "collection", set_field(3, subject="email"), True, True),
    ("collection: a store that is not extra", "collection", set_field(3, store="main"), False, False),
    ("collection: a store of extra", "collection", set_field(3, store="extra"), True, True),
    # Once SCHEMA_STRICTER: a name is a name, a message is text, a list of principals sits under edit, read or hidden.
    ("collection: an empty name", "collection", put("name", ""), False, False),
    ("collection: a null name", "collection", put("name", None), False, False),
    ("collection: an empty collection key", "collection", lambda p: {**{k: v for k, v in p.items() if k != "name"}, "collection": ""}, False, False),
    ("collection: a unique message that is null", "collection", put("unique", [{"fields": ["note"], "message": None}]), False, False),
    ("collection: a locked_when message that is null", "collection",
     put("locked_when", [{"when": {"status": "posted"}, "message": None}]), False, False),
    ("collection: a principal mapped to a list of principals", "collection", set_field(3, permissions={"owner": ["role:a"]}), False, False),
    ("collection: a role mapped to a list of principals", "collection", set_field(3, permissions={"role:admin": ["role:a"]}), False, False),
    ("collection: the engine's synonym of an access level as a list key", "collection", set_field(3, permissions={"write": ["role:a"]}), False, False),
    ("collection: an access level in capitals as a list key", "collection", set_field(3, permissions={"Edit": ["role:a"]}), False, False),
    ("collection: default mapped to a list", "collection", set_field(3, permissions={"default": ["edit"]}), False, False),
    ("collection: a roles entry mapped to a list", "collection", set_field(3, permissions={"roles": {"sales": ["role:a"]}}), False, False),
    ("collection: edit, read and hidden each mapped to principals", "collection",
     set_field(3, permissions={"edit": ["role:a"], "read": ["registered"], "hidden": ["public"], "default": "read"}), True, True),
    ("collection: a list of principals with an empty one", "collection", set_field(3, permissions={"edit": [""]}), False, False),
    ("collection: edit mapped to a level, as a principal's name", "collection", set_field(3, permissions={"edit": "read"}), True, True),
    # Once SCHEMA_STRICTER: a length is a whole number of at least 0, a pattern a regular expression.
    ("collection: a min_length below zero", "collection", set_field(3, validation={"min_length": -1}), False, False),
    ("collection: a min_length with a fraction", "collection", set_field(3, validation={"min_length": 2.5}), False, False),
    ("collection: a min_length written as text", "collection", set_field(3, validation={"min_length": "3"}), False, False),
    ("collection: a min_length that is a boolean", "collection", set_field(3, validation={"min_length": True}), False, False),
    ("collection: a min_length that is a list", "collection", set_field(3, validation={"min_length": [3]}), False, False),
    ("collection: a max_length below zero", "collection", set_field(3, validation={"max_length": -1}), False, False),
    ("collection: a max_length with a fraction", "collection", set_field(3, validation={"max_length": 9.5}), False, False),
    ("collection: a max_length written as text", "collection", set_field(3, validation={"max_length": "20"}), False, False),
    ("collection: a max_length that is empty text", "collection", set_field(3, validation={"max_length": ""}), False, False),
    ("collection: lengths of 0 and 3", "collection", set_field(3, validation={"min_length": 0, "max_length": 3}), True, True),
    ("collection: a whole length written 3.0", "collection", set_field(3, validation={"max_length": 3.0}), True, True),
    ("collection: a pattern that is not a regular expression", "collection", set_field(3, validation={"pattern": "("}), False, False),
    ("collection: a pattern with an unclosed class", "collection", set_field(3, validation={"pattern": "[a-"}), False, False),
    ("collection: a pattern that is not text", "collection", set_field(3, validation={"pattern": 5}), False, False),
    # Python's `re` compiles these; they are outside the dialect two engines read alike.
    ("collection: a pattern with an inline flag", "collection", set_field(3, validation={"pattern": "(?i)[a-z]+"}), False, False),
    ("collection: a pattern with a lookbehind", "collection", set_field(3, validation={"pattern": "(?<=a)b"}), False, False),
    ("collection: a pattern with a named group", "collection", set_field(3, validation={"pattern": "(?P<y>[0-9]{4})"}), False, False),
    ("collection: a pattern with a backreference", "collection", set_field(3, validation={"pattern": "([a-z])\\1"}), False, False),
    ("collection: a pattern with a word boundary", "collection", set_field(3, validation={"pattern": "\\bword\\b"}), False, False),
    ("collection: a pattern with a possessive quantifier", "collection", set_field(3, validation={"pattern": "[a-z]++"}), False, False),
    ("collection: a pattern with an unescaped brace", "collection", set_field(3, validation={"pattern": "{value}"}), False, False),
    # Once SCHEMA_STRICTER: names the engine looks up, and one computation per field.
    ("collection: a field with both formula and rollup", "collection",
     add_field(name="t", type="computed", formula="qty + 1", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'c'}), False, False),
    ("collection: a rollup collection that is not a name", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'bad name!', 'fk_field': 'w', 'op': 'sum', 'field': 'c'}), False, False),
    ("collection: a rollup collection that is not text", "collection",
     add_field(name="t", type="computed", rollup={'collection': 5, 'fk_field': 'w', 'op': 'sum', 'field': 'c'}), False, False),
    ("collection: a rollup fk_field that is not a name", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': '1x', 'op': 'sum', 'field': 'c'}), False, False),
    ("collection: a rollup field that is not a name", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'a b'}), False, False),
    ("collection: a rollup where that is a list", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'c', 'where': ['a']}), False, False),
    ("collection: a rollup where that is text", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'c', 'where': 'a=1'}), False, False),
    ("collection: a rollup where that names a bad field", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'c', 'where': {'bad key': 1}}), False, False),
    ("collection: a rollup where with a list value", "collection",
     add_field(name="t", type="computed", rollup={'collection': 'gadgets', 'fk_field': 'w', 'op': 'sum', 'field': 'c', 'where': {'a': [1]}}), False, False),
    ("collection: a relation display_field that is not a name", "collection",
     set_field(1, relation={"collection": "gadgets", "display_field": "full name"}), False, False),
    ("collection: a relation display_field that is not text", "collection",
     set_field(1, relation={"collection": "gadgets", "display_field": 5}), False, False),
    ("collection: a rollup with where, names and a bool value", "collection",
     add_field(name="t", type="computed", rollup={"collection": "gadgets", "fk_field": "w", "op": "sum", "field": "c", "where": {"paid": True, "n": 3}}), True, True),
    ("collection: a relation display_field that is a name", "collection",
     set_field(1, relation={"collection": "gadgets", "display_field": "full_name"}), True, True),
    ("collection: a formula on a computed field", "collection", add_field(name="t", type="computed", formula="qty + 1"), True, True),
    ("collection: a pattern that is a regular expression", "collection", set_field(3, validation={"pattern": "^[a-z]+$"}), True, True),
    ("collection: an exclusive_min written with an underscore", "collection", set_field(2, validation={"exclusive_min": "1_0"}), False, False),
    ("collection: an exclusive_max written with an underscore", "collection", set_field(2, validation={"exclusive_max": "1_000"}), False, False),
    ("collection: exclusive bounds written as text", "collection", set_field(2, validation={"exclusive_min": " 0 ", "exclusive_max": "1e3"}), True, True),
    # --- package --------------------------------------------------------
    ("package: not an object", "package", lambda p: [], False, False),
    ("package: no id", "package", drop("id"), False, False),
    ("package: an upper-case id", "package", put("id", "Widgets"), False, False),
    ("package: no name", "package", drop("name"), False, False),
    ("package: a blank name", "package", put("name", "   "), False, False),
    ("package: no version", "package", drop("version"), False, False),
    ("package: a bad version", "package", put("version", "!!"), False, False),
    ("package: compatibility not an object", "package", put("compatibility", []), False, False),
    ("package: dependencies not a list", "package", put("dependencies", "app-nav"), False, False),
    ("package: a bad dependency id", "package", put("dependencies", ["App Nav"]), False, False),
    ("package: an object with no path", "package", put("objects", [{"id": "site_x"}]), False, False),
    ("package: an object with a bad id", "package", put("objects", [{"id": "site-x", "path": "a.py"}]), False, False),
    ("package: an absolute path", "package", put("schemas", [{"collection": "widgets", "path": "/etc/passwd"}]), False, False),
    ("package: a path that climbs out", "package", put("seed", [{"collection": "widgets", "path": "../x.tsv"}]), False, False),
    ("package: a bad collection name", "package", put("schemas", [{"collection": "a b", "path": "a.json"}]), False, False),
    ("package: a permissions entry with no path", "package", put("permissions", [{}]), False, False),
    ("package: a migration with a bad id", "package", put("migrations", [{"id": "-x", "path": "a.py"}]), False, False),
    ("package: a connector with a bad entry", "package", put("connectors", [{"collection": "widgets", "module": "a.py", "entry": "not valid"}]), False, False),
    ("package: a schedule with a bad id", "package", put("schedules", [{"id": "Nightly", "object_id": "x", "schedule": "10 6 * * *"}]), False, False),
    ("package: a schedule type weekly", "package", put("schedules", [{"id": "n", "object_id": "x", "schedule": "10 6 * * *", "type": "weekly"}]), False, False),
    ("package: a schedule method PATCH", "package", put("schedules", [{"id": "n", "object_id": "x", "schedule": "10 6 * * *", "method": "PATCH"}]), False, False),
    ("package: a schedule payload that is a list", "package", put("schedules", [{"id": "n", "object_id": "x", "schedule": "10 6 * * *", "payload": []}]), False, False),
    ("package: a cron with three fields", "package", put("schedules", [{"id": "n", "object_id": "x", "schedule": "* * *"}]), False, False),
    ("package: a one-time schedule that is not a timestamp", "package", put("schedules", [{"id": "n", "object_id": "x", "type": "onetime", "schedule": "tomorrow"}]), False, False),
    ("package: a schedule with no schedule", "package", put("schedules", [{"id": "n", "object_id": "x"}]), False, False),
    ("package: a nav path without a slash", "package", put("nav", [{"id": "n", "label": "N", "path": "widgets"}]), False, False),
    ("package: a nav path with a space", "package", put("nav", [{"id": "n", "label": "N", "path": "/a b"}]), False, False),
    ("package: a nav surface that is not one", "package", put("nav", [{"id": "n", "label": "N", "path": "/n", "surface": "private"}]), False, False),
    ("package: a nav order that is a string", "package", put("nav", [{"id": "n", "label": "N", "path": "/n", "order": "5"}]), False, False),
    ("package: a nav order that is a bool", "package", put("nav", [{"id": "n", "label": "N", "path": "/n", "order": True}]), False, False),
    ("package: a nav entry with no label", "package", put("nav", [{"id": "n", "path": "/n"}]), False, False),
    ("package: attention naming neither source", "package", put("attention", [{"id": "a", "label": "A", "path": "/a"}]), False, False),
    ("package: attention naming both sources", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x", "collection": "widgets", "where": {"status": "x"}}]), False, False),
    ("package: a declared count with no where", "package", put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets"}]), False, False),
    ("package: where without a collection", "package", put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x", "where": {"status": "x"}}]), False, False),
    ("package: detail without a collection", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x", "detail": {"op": "count", "text": "t"}}]), False, False),
    ("package: reads on a declared count", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "x"}, "reads": ["widgets"]}]), False, False),
    ("package: a bad attention severity", "package", put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x", "severity": "high"}]), False, False),
    ("package: attention reads not a list", "package", put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x", "reads": "orders"}]), False, False),
    ("package: a bare list in where", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": ["a", "b"]}}]), False, False),
    ("package: an unknown op in where", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": {"op": "like", "value": "a"}}}]), False, False),
    ("package: a condition with an extra key", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": {"op": "eq", "value": "a", "x": 1}}}]), False, False),
    ("package: older_than_days that is negative", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a", "d": {"op": "older_than_days", "value": -1}}}]), False, False),
    ("package: older_than_days setting with no default", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a", "d": {"op": "older_than_days", "value": {"setting": "a.b"}}}}]), False, False),
    ("package: a detail part with an unknown key", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "count", "text": "t", "x": 1}}]), False, False),
    ("package: a count detail with a field", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "count", "text": "t", "field": "qty"}}]), False, False),
    ("package: a sum detail with no field", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "sum", "text": "t"}}]), False, False),
    ("package: a detail text with another placeholder", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "count", "text": "{n} old"}}]), False, False),
    ("package: a cents format on a count", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "count", "text": "t", "format": "cents"}}]), False, False),
    ("package: show_zero not a bool", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "a"}, "detail": {"op": "count", "text": "t", "show_zero": "yes"}}]), False, False),
    # Once SCHEMA_STRICTER: object_packages._normalize_manifest now refuses a
    # section or entry key DRON does not define (a typo such as "schedule"
    # used to ship nothing and install cleanly).
    ("package: a section nobody reads", "package", put("widgets", []), False, False),
    ("package: an unknown key in an entry", "package", put("objects", [{"id": "site_x", "path": "a.py", "kind": "page"}]), False, False),
    # Once SCHEMA_STRICTER: a value of the wrong type is refused, not coerced.
    ("package: nav_optional given as a string", "package", put("nav_optional", "yes"), False, False),
    ("package: a description that is a number", "package", put("description", 5), False, False),
    # Once SCHEMA_STRICTER: refused with DRON's spelling rather than lower-cased.
    ("package: a schedule type in capitals", "package",
     put("schedules", [{"id": "n", "object_id": "x", "schedule": "10 6 * * *", "type": "CRON"}]), False, False),
    ("package: a nav surface in capitals", "package",
     put("nav", [{"id": "n", "label": "N", "path": "/n", "surface": "Public"}]), False, False),
    # --- permissions ------------------------------------------------------
    ("permissions: not an object", "permissions", lambda p: 5, False, False),
    ("permissions: no rules key", "permissions", lambda p: {}, False, False),
    ("permissions: rules not a list", "permissions", put("rules", {}), False, False),
    ("permissions: retracted not a list", "permissions", put("retracted", {}), False, False),
    ("permissions: a rule that is not an object", "permissions", put("rules", ["allow"]), False, False),
    ("permissions: no effect", "permissions", drop("rules.0.effect"), False, False),
    ("permissions: effect permit", "permissions", put("rules.0.effect", "permit"), False, False),
    ("permissions: no principal", "permissions", drop("rules.0.principal"), False, False),
    ("permissions: no actions", "permissions", drop("rules.0.actions"), False, False),
    ("permissions: empty actions", "permissions", put("rules.0.actions", []), False, False),
    ("permissions: actions a string", "permissions", put("rules.0.actions", "read"), False, False),
    ("permissions: owner_fallback as an allow", "permissions", put("rules.0.principal", "owner_fallback"), False, False),
    ("permissions: row_filter a list", "permissions", put("rules.0.row_filter", []), False, False),
    ("permissions: fields a string", "permissions", put("rules.0.fields", "id"), False, False),
    ("permissions: denied_fields with a blank", "permissions", put("rules.0.denied_fields", [""]), False, False),
    ("permissions: reason a list", "permissions", put("rules.0.reason", ["x"]), False, False),
    ("permissions: an empty principal", "permissions", put("rules.0.principal", ""), False, False),
    # Once SCHEMA_STRICTER: the package loader now holds every rule to DRON
    # (object_permissions.check_rule_declaration), so a misspelt row_filter, an
    # unknown action, principal, operator or $-variable, a boolean filter value
    # and a capitalised effect refuse the install instead of loading as a rule
    # that does something other than what it says.
    ("permissions: a rule key nobody reads", "permissions", put("rules.0.because", "x"), False, False),
    ("permissions: an action that is not one", "permissions", put("rules.0.actions", ["frobnicate"]), False, False),
    ("permissions: a principal that is not one", "permissions", put("rules.0.principal", "admin"), False, False),
    ("permissions: an effect in capitals", "permissions", put("rules.0.effect", "ALLOW"), False, False),
    ("permissions: a boolean filter value", "permissions", put("rules.0.row_filter", {"is_public": True}), False, False),
    ("permissions: a null equality", "permissions", put("rules.0.row_filter", {"owner_id": {"op": "eq", "value": None}}), False, False),
    ("permissions: a condition with no value", "permissions", put("rules.0.row_filter", {"owner_id": {"op": "eq"}}), False, False),
    ("permissions: an operator that is not one", "permissions", put("rules.0.row_filter", {"a": {"op": "like", "value": "x"}}), False, False),
    ("permissions: a variable that is not one", "permissions", put("rules.0.row_filter", {"owner_id": "$userid"}), False, False),
    ("permissions: an expiry that is not a date", "permissions", put("rules.0.expires_at", "tomorrow"), False, False),
    ("permissions: a numeric collection", "permissions", put("rules.0.collection", 5), False, False),
    ("permissions: a bare list file", "permissions", lambda p: p["rules"], False, False),
]

# Cases where the loader accepts and the schema refuses (SCHEMA_STRICTER) and
# where the loader refuses and the schema cannot (LOADER_ONLY). Each carries
# which side is right and why, and what to do about it. SCHEMA_STRICTER is
# empty: every class of declaration the schema refuses, the package loader
# refuses at install (unknown keys, unknown names, coercion, synonyms, and the
# value checks: a bound that is not a number, an access level, a relation with
# no collection, a formula or rollup that cannot apply, a hook name, a list
# mode). Each was moved to AGREE as it was fixed, with a note saying so. A new
# disagreement found before it is fixed goes here, with why; the test that
# reads the list is skipped while it is empty.
SCHEMA_STRICTER = []

LOADER_ONLY = [
    ("collection: required_when naming a field the schema lacks", "collection", set_field(3, validation={"required_when": {"nope": "x"}}),
     "needs the whole field list"),
    ("collection: required_when naming the field itself", "collection", set_field(3, validation={"required_when": {"note": "x"}}),
     "compares a key with the field it sits on"),
    ("collection: locked_when fields naming a field the schema lacks", "collection",
     put("locked_when", [{"when": {"status": "posted"}, "fields": ["nope"]}]), "needs the whole field list"),
    ("collection: locked_when fields naming id", "collection",
     put("locked_when", [{"when": {"status": "posted"}, "fields": ["id"]}]), "id is a field name the schema allows"),
    ("collection: bounds that leave no value", "collection", set_field(2, validation={"exclusive_min": 5, "max": 5}),
     "arithmetic across keys"),
    ("collection: unique naming a field twice", "collection", put("unique", [{"fields": ["note"], "scope": ["note"]}]),
     "duplicates across two arrays"),
    ("collection: unique on a computed field", "collection",
     lambda p: (p["fields"].append({"name": "c", "type": "computed"}), p.update(unique=[{"fields": ["c"]}]))[1],
     "needs the field list"),
    ("collection: unique on an extra-stored field", "collection",
     lambda p: (p["fields"].append({"name": "x", "store": "extra"}), p.update(unique=[{"fields": ["x"]}]))[1],
     "needs the field list"),
    ("collection: two locked checks with one name", "collection",
     put("locked_checks", [{"object": "hook_x"}, {"object": "hook_x"}]), "duplicates across entries"),
    ("package: a manifest id that is not its directory's", "package", lambda p: p, "needs the directory name"),
    ("package: a duplicate nav id", "package",
     put("nav", [{"id": "n", "label": "N", "path": "/n"}, {"id": "n", "label": "M", "path": "/m"}]), "duplicates across entries"),
    ("package: a duplicate schedule id", "package",
     put("schedules", [{"id": "n", "object_id": "x", "schedule": "10 6 * * *"}, {"id": "n", "object_id": "x", "schedule": "10 6 * * *"}]),
     "duplicates across entries"),
    ("package: a duplicate attention id", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "object_id": "x"}, {"id": "a", "label": "A", "path": "/a", "object_id": "x"}]),
     "duplicates across entries"),
    ("package: a declared count with no literal equality", "package",
     put("attention", [{"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"qty": {"op": "gt", "value": 1}}}]),
     "'at least one property is a literal' is not expressible over an object's values"),
]


def _loader_for(kind):
    return KINDS[kind][0]


def _case_params(cases):
    return [pytest.param(*case, id=case[0]) for case in cases]


def _payload(kind, change):
    return edit(kind, change)


# The manifest's `dron` key (docs/dron.md, "Versioning"). The schema can say
# what a version looks like; which versions this server reads is the loader's
# alone, so a well-formed version it cannot read is LOADER_ONLY.
AGREE += [
    ("package: dron naming the version the server reads", "package", put("dron", object_packages.DRON_VERSION), True, True),
    ("package: dron naming an earlier minor", "package", put("dron", "0.1"), True, True),
    ("package: dron as a number", "package", put("dron", 0.2), False, False),
    ("package: dron with a patch part", "package", put("dron", "0.2.0"), False, False),
    ("package: dron with a leading v", "package", put("dron", "v0.2"), False, False),
    ("package: dron with a leading zero", "package", put("dron", "0.02"), False, False),
    ("package: dron blank", "package", put("dron", ""), False, False),
]
LOADER_ONLY += [
    ("package: dron naming a later minor", "package", put("dron", "0.4"),
     "which versions this server reads is the engine's, not the schema's"),
    ("package: dron naming another major", "package", put("dron", "1.0"),
     "which versions this server reads is the engine's, not the schema's"),
]


# A transition guard's principal (owner decision A6): the permission rules'
# grammar, less the deny-only owner_fallback marker.
def _guarded(entry):
    return set_field(1, default="draft", transitions={"draft": [entry], "posted": []})


AGREE += [
    ("collection: a guard principal with a when", "collection",
     _guarded({"to": "posted", "principal": "role:manager", "when": {"owner_id": "$user_id"}}), True, True),
    ("collection: a guard principal alone", "collection", _guarded({"to": "posted", "principal": "owner"}), True, True),
    ("collection: a guard principal for a plan", "collection",
     _guarded({"to": "posted", "principal": "subscription:pro"}), True, True),
    ("collection: a guard principal that is a bare role name", "collection",
     _guarded({"to": "posted", "principal": "manager"}), False, False),
    ("collection: a guard principal with an empty role", "collection",
     _guarded({"to": "posted", "principal": "role:"}), False, False),
    ("collection: a guard principal owner_fallback", "collection",
     _guarded({"to": "posted", "principal": "owner_fallback"}), False, False),
    ("collection: a guard principal that is not text", "collection",
     _guarded({"to": "posted", "principal": ["role:manager"]}), False, False),
]
LOADER_ONLY += [
    ("collection: a move listed twice, one entry naming a principal", "collection",
     set_field(1, transitions={"draft": ["posted", {"to": "posted", "principal": "role:manager"}], "posted": []}),
     "duplicates across entries"),
]


# Round 4: manifest values the loader used to read as absent or as a default.
_MANIFEST_NULLS = ("attention", "nav", "objects", "schemas", "seed", "permissions", "schedules",
                   "connectors", "dependencies", "migrations", "description", "compatibility")
_ATT = {"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "draft"}}


def _entry_with(section, base_entry, **keys):
    return put(section, [{**base_entry, **keys}])


AGREE += [(f"package: a null {name}", "package", put(name, None), False, False) for name in _MANIFEST_NULLS]
AGREE += [
    ("package: a compatibility value that is not text", "package", put("compatibility", {"object_server": 1}), False, False),
    ("package: a schedule description that is not text", "package",
     _entry_with("schedules", {"id": "n", "object_id": "x", "schedule": "10 6 * * *"}, description=5), False, False),
    ("package: a connector entry that is blank", "package",
     _entry_with("connectors", {"collection": "widgets", "module": "a.py"}, entry=""), False, False),
    ("package: a connector entry that is not text", "package",
     _entry_with("connectors", {"collection": "widgets", "module": "a.py"}, entry=3), False, False),
    ("package: a nav blurb that is not text", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, blurb=5), False, False),
    ("package: a nav group that is null", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, group=None), False, False),
    ("package: a nav order that is null", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, order=None), False, False),
    ("package: a nav order that is blank", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, order=""), False, False),
    ("package: a nav surface that is null", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, surface=None), False, False),
    ("package: a nav surface that is blank", "package", _entry_with("nav", {"id": "n", "label": "N", "path": "/n"}, surface=""), False, False),
    ("package: an attention group that is not text", "package", _entry_with("attention", _ATT, group=3), False, False),
    ("package: an attention nav_id that is blank", "package", _entry_with("attention", _ATT, nav_id=""), False, False),
    ("package: an attention nav_id that is null", "package", _entry_with("attention", _ATT, nav_id=None), False, False),
    ("package: an attention severity that is null", "package", _entry_with("attention", _ATT, severity=None), False, False),
    ("package: an attention severity that is blank", "package", _entry_with("attention", _ATT, severity=""), False, False),
    ("package: an attention severity in another case", "package", _entry_with("attention", _ATT, severity="Urgent"), False, False),
    ("package: an attention severity that is not one", "package", _entry_with("attention", _ATT, severity="dire"), False, False),
    ("package: attention reads that is blank", "package",
     put("attention", [{"id": "p", "label": "P", "path": "/p", "object_id": "x", "reads": ""}]), False, False),
    ("package: attention reads that is null", "package",
     put("attention", [{"id": "p", "label": "P", "path": "/p", "object_id": "x", "reads": None}]), False, False),
    ("package: attention reads that is empty", "package",
     put("attention", [{"id": "p", "label": "P", "path": "/p", "object_id": "x", "reads": []}]), True, True),
    ("package: attention detail that is null", "package", _entry_with("attention", _ATT, detail=None), False, False),
    ("package: attention detail that is empty", "package", _entry_with("attention", _ATT, detail=[]), False, False),
    ("package: attention detail that is an empty object", "package", _entry_with("attention", _ATT, detail={}), False, False),
    ("package: attention detail that is blank", "package", _entry_with("attention", _ATT, detail=""), False, False),
    ("package: a detail format that is null", "package",
     _entry_with("attention", _ATT, detail=[{"op": "count", "text": "n", "format": None}]), False, False),
    ("package: a detail format that is 0", "package",
     _entry_with("attention", _ATT, detail=[{"op": "count", "text": "n", "format": 0}]), False, False),
    ("package: a detail format that is blank", "package",
     _entry_with("attention", _ATT, detail=[{"op": "count", "text": "n", "format": ""}]), False, False),
    ("package: a detail op that is not text", "package",
     _entry_with("attention", _ATT, detail=[{"op": 0, "text": "n"}]), False, False),
    ("package: a where operator that is null", "package",
     _entry_with("attention", _ATT, where={"status": {"op": None, "value": "x"}}), False, False),
    ("package: a where operator that is blank", "package",
     _entry_with("attention", _ATT, where={"status": {"op": "", "value": "x"}}), False, False),
    ("package: a where operator that is a number", "package",
     _entry_with("attention", _ATT, where={"status": {"op": 0, "value": "x"}}), False, False),
    ("package: a where condition with no operator", "package",
     _entry_with("attention", _ATT, where={"status": {"value": "x"}}), False, False),
    ("package: a where operator in capitals", "package",
     _entry_with("attention", _ATT, where={"status": "draft", "n": [{"op": "GT", "value": "1"}]}), False, False),
    ("package: a detail where operator that is a list", "package",
     _entry_with("attention", _ATT, detail=[{"op": "count", "text": "n", "where": {"o": {"op": [], "value": "x"}}}]), False, False),
]


# Date bounds (validation.min / max on a date field) and set_on_create.
_STAFF_EDIT = {"edit": ["role:staff"], "default": "read"}
AGREE += [
    ("collection: a date no earlier than today", "collection",
     add_field(name="due", type="date", validation={"min": "today"}), True, True),
    ("collection: a datetime within a window of days", "collection",
     add_field(name="due", type="datetime", validation={"min": "today-30", "max": "today+90"}), True, True),
    ("collection: fixed days as date bounds", "collection",
     add_field(name="due", type="date", validation={"min": "2026-01-01", "max": "2026-12-31"}), True, True),
    ("collection: a number as a date bound", "collection",
     add_field(name="due", type="date", validation={"min": 5}), False, False),
    ("collection: a date bound in capitals", "collection",
     add_field(name="due", type="date", validation={"min": "Today"}), False, False),
    ("collection: a date bound with spaces", "collection",
     add_field(name="due", type="date", validation={"min": "today + 1"}), False, False),
    ("collection: a date bound in weeks", "collection",
     add_field(name="due", type="date", validation={"max": "today+2w"}), False, False),
    ("collection: now as a date bound", "collection",
     add_field(name="due", type="datetime", validation={"min": "now"}), False, False),
    ("collection: a time of day as a date bound", "collection",
     add_field(name="due", type="datetime", validation={"min": "2026-01-01T09:00:00Z"}), False, False),
    ("collection: today+0", "collection",
     add_field(name="due", type="date", validation={"min": "today+0"}), False, False),
    ("collection: a date bound on a number", "collection", set_field(2, validation={"min": "today"}), False, False),
    ("collection: a date bound on a text field", "collection", set_field(3, validation={"max": "2026-01-01"}), False, False),
    ("collection: an exclusive bound on a date", "collection",
     add_field(name="due", type="date", validation={"exclusive_min": "today"}), False, False),
    ("collection: set_on_create with permissions to fall back on", "collection",
     set_field(2, set_on_create=True, permissions=_STAFF_EDIT), True, True),
    ("collection: set_on_create false", "collection", set_field(2, set_on_create=False), True, True),
    ("collection: set_on_create as text", "collection",
     set_field(2, set_on_create="yes", permissions=_STAFF_EDIT), False, False),
    ("collection: set_on_create with no permissions", "collection", set_field(2, set_on_create=True), False, False),
    ("collection: set_on_create on a read-only field", "collection",
     set_field(2, set_on_create=True, read_only=True, permissions=_STAFF_EDIT), False, False),
    ("collection: set_on_create on a computed field", "collection",
     add_field(name="both", type="computed", formula="qty + 1", set_on_create=True, permissions=_STAFF_EDIT), False, False),
    ("collection: set_on_create on a state field", "collection",
     set_field(1, set_on_create=True, permissions=_STAFF_EDIT, transitions={"draft": ["posted"], "posted": []}), False, False),
]
AGREE += [
    ("collection: set_on_create on owner_id", "collection",
     add_field(name="owner_id", type="text", set_on_create=True, permissions=_STAFF_EDIT), False, False),
    ("collection: set_on_create on created_by", "collection",
     add_field(name="created_by", type="text", set_on_create=True, permissions=_STAFF_EDIT), False, False),
]
LOADER_ONLY += [
    ("collection: set_on_create on a field a locked_when rule reads", "collection",
     several(set_field(3, set_on_create=True, permissions=_STAFF_EDIT),
             put("locked_when", [{"when": {"note": "final"}, "except": []}])),
     "compares a field key with a root-level rule"),
    ("collection: a date bound that is not a day of the calendar", "collection",
     add_field(name="due", type="date", validation={"min": "2026-02-30"}),
     "the pattern reads digits, not the calendar"),
    ("collection: date bounds that leave no day", "collection",
     add_field(name="due", type="date", validation={"min": "today+7", "max": "today"}),
     "comparing two bounds is not expressible"),
    ("collection: set_on_create where nobody is read", "collection",
     set_field(2, set_on_create=True, permissions={"edit": ["role:staff"]}),
     "which levels a permissions object gives is the engine's reading (a bare key is a role)"),
    ("collection: set_on_create where the field is hidden from everyone", "collection",
     set_field(2, set_on_create=True, permissions="hidden"),
     "which levels a permissions object gives is the engine's reading"),
]


@pytest.mark.parametrize("label,kind,change,loader_accepts,schema_accepts", _case_params(AGREE))
def test_the_loader_and_the_schema_agree(label, kind, change, loader_accepts, schema_accepts):
    payload = _payload(kind, change)
    loader, schema_file = KINDS[kind]
    refusal = loader(copy.deepcopy(payload))
    errors = schema_errors(payload, schema_file)
    assert (refusal is None) is loader_accepts, f"loader: {refusal!r}"
    assert (not errors) is schema_accepts, f"schema errors: {errors}"


@pytest.mark.parametrize("label,kind,change,why", _case_params(SCHEMA_STRICTER))
def test_where_the_loader_is_laxer_than_the_schema_the_schema_is_right(label, kind, change, why):
    payload = _payload(kind, change)
    loader, schema_file = KINDS[kind]
    assert loader(copy.deepcopy(payload)) is None, "the loader now refuses this: move it to AGREE"
    assert schema_errors(payload, schema_file), "the schema now accepts this: it is no longer stricter"


@pytest.mark.parametrize("label,kind,change,why", _case_params(LOADER_ONLY))
def test_what_only_the_loader_can_see_is_listed(label, kind, change, why):
    payload = _payload(kind, change)
    loader, schema_file = KINDS[kind]
    if label == "package: a manifest id that is not its directory's":
        assert package_loader_refuses(payload, package_id="other") is not None
        assert not schema_errors(payload, schema_file)
        return
    assert loader(copy.deepcopy(payload)) is not None, "the loader accepts this now: move it to AGREE"
    assert not schema_errors(payload, schema_file), "the schema refuses this now: move it to AGREE"


# --- the deployment policy document (dron/dron-policy.schema.json) ------------
#
# The policy a box keeps at data/permissions/policy.json. The engine's own
# reading (object_permissions.policy_from_dict) is lenient on purpose: a box
# must not stop serving over its own file. The schema is the intended
# definition, so every case below is either one both sides refuse or a place
# where the engine is laxer, written down with which side is right.

def policy_engine_refuses(payload) -> str | None:
    try:
        object_permissions.policy_from_dict(copy.deepcopy(payload))
    except ValueError as exc:
        return str(exc)
    return None


_RULE = {"effect": "allow", "principal": "public", "actions": ["read"], "collection": "widgets"}


def _policy(**keys):
    return {"access_mode": "role_based", **keys}


def _rule(**keys):
    return _policy(rules=[{**_RULE, **keys}])


def test_the_built_in_default_policy_validates():
    default = object_permissions.policy_to_dict(object_permission_store.DEFAULT_POLICY)
    assert not schema_errors(default, POLICY_SCHEMA)
    assert policy_engine_refuses(default) is None


def test_the_starter_policy_validates_and_the_engine_reads_it():
    starter = object_permission_store.starter_policy_payload()
    assert not schema_errors(starter, POLICY_SCHEMA)
    assert policy_engine_refuses(starter) is None
    assert starter["roles"], "the starter policy lists the role presets"


def test_a_policy_the_engine_writes_back_validates():
    """policy_to_dict adds the defaults a hand-written file leaves out."""
    starter = object_permission_store.starter_policy_payload()
    again = object_permissions.policy_to_dict(object_permissions.policy_from_dict(starter))
    assert not schema_errors(again, POLICY_SCHEMA)


def _json_blocks(path: Path):
    text = path.read_text(encoding="utf-8")
    for block in re.findall(r"```json\n(.*?)\n```", text, flags=re.S):
        try:
            yield json.loads(block)
        except ValueError:
            continue  # an excerpt with "..." in it


def _documented_policies():
    for name in ("permissions-model.md", "http-api-contract.md"):
        for document in _json_blocks(ROOT / "docs" / name):
            if not isinstance(document, dict):
                continue
            policy = document.get("policy", document)
            # a status report also says access_mode; it is not a policy
            if isinstance(policy, dict) and "access_mode" in policy and "policy_file_exists" not in policy:
                yield pytest.param(policy, id=f"{name}:{policy.get('access_mode')}:{len(str(policy))}")


@pytest.mark.parametrize("policy", list(_documented_policies()))
def test_every_policy_the_docs_print_validates(policy):
    assert not schema_errors(policy, POLICY_SCHEMA)
    assert policy_engine_refuses(policy) is None
    assert object_permissions.policy_declaration_problems(policy) == []


def test_the_docs_print_policies_for_this_test_to_read():
    assert len(list(_documented_policies())) >= 4


def test_the_policy_schema_reuses_the_rule_definition_packages_are_held_to():
    document = VALIDATOR.document(POLICY_SCHEMA)
    assert document["properties"]["rules"]["items"] == {"$ref": "dron-permissions.schema.json#/$defs/rule"}
    assert "rule" in VALIDATOR.document(PERMISSIONS_SCHEMA)["$defs"]


# (label, policy) that the engine and the schema both refuse.
POLICY_BOTH_REFUSE = [
    ("not an object", []),
    ("an access mode that does not exist", _policy(access_mode="open")),
    ("an access mode in capitals", _policy(access_mode="PUBLIC")),
    ("an access mode that is a number", _policy(access_mode=5)),
    ("roles as a list", _policy(roles=[])),
    ("a role whose metadata is text", _policy(roles={"a": "x"})),
    ("a role with a blank name", _policy(roles={"": {}})),
    ("user_roles as a list", _policy(user_roles=[])),
    ("a user's roles as text", _policy(user_roles={"u": "admin"})),
    ("a user's role that is blank", _policy(user_roles={"u": [""]})),
    ("admin_roles null", _policy(admin_roles=None)),
    ("admin_roles as text", _policy(admin_roles="admin")),
    ("rules as an object", _policy(rules={})),
    ("rules null", _policy(rules=None)),
    ("a rule that is text", _policy(rules=["x"])),
    ("a rule with an effect that is not one", _rule(effect="permit")),
    ("a rule with no actions", _rule(actions=[])),
    ("a row filter that is a list", _rule(row_filter=[])),
    ("owner_fallback on an allow", _rule(principal="owner_fallback")),
    ("on_behalf for everyone signed in", _rule(principal="registered", actions=["create"], on_behalf=True)),
    ("on_behalf as text", _rule(on_behalf="yes")),
    ("combining that is not a mode", _policy(combining="strict")),
    ("combining in capitals", _policy(combining="Legacy")),
]

# (label, policy) that both accept, so the schema is not simply refusing everything.
POLICY_BOTH_ACCEPT = [
    ("nothing at all", {}),
    ("a schema pointer", {"$schema": "../../dron/dron-policy.schema.json"}),
    ("every access mode", _policy(access_mode="private")),
    ("nobody bypasses the rules", _policy(admin_roles=[])),
    ("a rule with a package tag", _rule(package="app-widgets")),
    ("a rule naming no resource", {"rules": [{"effect": "allow", "principal": "public", "actions": ["read"]}]}),
    ("roles and users", _policy(roles={"sales": {"label": "Sales"}}, user_roles={"7": ["sales"]},
                                admin_roles=["admin"])),
    ("an on_behalf staff grant", _rule(principal="role:clerk", actions=["create"], on_behalf=True)),
    ("combining legacy, written out", _policy(combining="legacy")),
    ("combining dron-1", _policy(combining="dron-1")),
    ("a require rule", _policy(rules=[_REQUIRE])),
]

# (label, policy, which side is right and why) where the engine's READING
# accepts what the schema refuses. The schema is right in every case, and
# since the save check every one is refused when an operator SAVES it
# (object_permissions.check_policy_declaration, through PUT /permissions/
# policy): a rule key spelt wrong used to be dropped, so a misspelt
# row_filter turned an allow into one covering EVERY row, and a deny with an
# unknown principal, a $-variable that is not one or an expiry that is not a
# date was silently never applied. They stay on this list, not the both-
# refuse one, because READING a stored file stays lenient on purpose: a box
# never stops serving, or changes a decision, over its own file. It reports
# each instead (object_permissions.stored_policy_findings). The two tests
# below the list pin both halves.
POLICY_ENGINE_LAXER = [
    ("an access mode left null", _policy(access_mode=None), "schema right, harmless: read as role_based, so say role_based"),
    ("an access mode left blank", _policy(access_mode=""), "schema right, harmless: read as role_based"),
    ("a user's role written as a number", _policy(user_roles={"u": [1]}), "schema right: the engine reads 1 as '1'"),
    ("a user's role listed twice", _policy(user_roles={"u": ["a", "a"]}), "schema right, harmless: the engine keeps one"),
    ("an effect in capitals", _rule(effect="ALLOW"), "schema right: DRON spells it 'allow'; the engine lowercases"),
    ("a misspelt rule key (row_filter)", _rule(rowfilter={"owner_id": "$user_id"}),
     "schema right and UNSAFE in the engine: the filter is dropped, so an allow covers every row"),
    ("an action that is not one", _rule(actions=["reed"]), "schema right, harmless: it matches nothing"),
    ("a principal that is not one", _rule(principal="admin"),
     "schema right: matches nobody; on a deny rule the deny is silently never applied"),
    ("a $-variable that is not one", _rule(row_filter={"o": "$userid"}),
     "schema right: on an allow it hides every row, on a deny it hides none"),
    ("a row-filter operator that is not one", _rule(row_filter={"o": {"op": "like", "value": "x"}}),
     "schema right: the engine raises at the first request that reads the rule"),
    ("a collection written as a number", _rule(collection=5), "schema right: the engine reads 5 as '5'"),
    ("an expiry that is not a date", _rule(expires_at="tomorrow"),
     "schema right: the engine never applies the rule, so a deny with a bad expiry is silently off"),
    ("an unknown top-level key", _policy(rulez=[]), "schema right: a misspelt rules is a policy with no rules"),
    ("a require with no row_filter", _policy(rules=[{k: v for k, v in _REQUIRE.items() if k != "row_filter"}]),
     "schema right and UNSAFE in the engine: a require with no filter holds for every row and refuses nothing"),
    ("a require with fields", _policy(rules=[{**_REQUIRE, "fields": ["id"]}]),
     "schema right, harmless: the engine ignores the list and judges the whole row"),
]


@pytest.mark.parametrize("label,policy", POLICY_BOTH_REFUSE, ids=[c[0] for c in POLICY_BOTH_REFUSE])
def test_a_bad_policy_is_refused_by_the_engine_and_by_the_schema(label, policy):
    assert policy_engine_refuses(policy) is not None, "the engine accepts this now: move it to the lenient list"
    assert schema_errors(policy, POLICY_SCHEMA)
    # A save runs the DRON check and then the engine's reading, so both refuse it there too.


@pytest.mark.parametrize("label,policy", POLICY_BOTH_ACCEPT, ids=[c[0] for c in POLICY_BOTH_ACCEPT])
def test_a_good_policy_is_accepted_by_the_engine_and_by_the_schema(label, policy):
    assert policy_engine_refuses(policy) is None
    assert not schema_errors(policy, POLICY_SCHEMA)


@pytest.mark.parametrize("label,policy,why", POLICY_ENGINE_LAXER, ids=[c[0] for c in POLICY_ENGINE_LAXER])
def test_where_the_engine_reads_a_stored_policy_more_loosely_than_the_schema_the_schema_is_right(label, policy, why):
    assert schema_errors(policy, POLICY_SCHEMA), "the schema accepts this now: it is no longer stricter"
    if label == "a row-filter operator that is not one":
        assert policy_engine_refuses(policy) is None  # raises later, at a request, not at load
    else:
        assert policy_engine_refuses(policy) is None, "the engine refuses this now: move it to the list both refuse"


@pytest.mark.parametrize("label,policy,why", POLICY_ENGINE_LAXER, ids=[c[0] for c in POLICY_ENGINE_LAXER])
def test_what_the_engine_reads_loosely_is_refused_at_save_and_reported_at_read(label, policy, why):
    """The save check refuses all of them (and only what the schema refuses:
    see the both-accept test below); a stored file holding one is read as
    before and the mistake is reported."""
    assert object_permissions.policy_declaration_problems(copy.deepcopy(policy))
    assert object_permissions.stored_policy_findings(copy.deepcopy(policy))


@pytest.mark.parametrize("label,policy", POLICY_BOTH_ACCEPT, ids=[c[0] for c in POLICY_BOTH_ACCEPT])
def test_a_policy_the_schema_accepts_passes_the_save_check(label, policy):
    assert object_permissions.policy_declaration_problems(copy.deepcopy(policy)) == []
    assert object_permissions.stored_policy_findings(copy.deepcopy(policy)) == []


def test_a_stored_policy_with_a_misspelt_rule_key_is_still_read_as_it_always_was():
    """Pinned so nobody tightens the stored-policy reading by accident: a
    save refuses this, but a box loads its own file as it always did (and
    reports the mistake; tests/test_policy_strict_save.py)."""
    policy = object_permissions.policy_from_dict(_rule(rowfilter={"owner_id": "$user_id"}))
    assert policy.rules[0].row_filter == {}


# --- the exchange envelope (dron/dron-document.schema.json) ------------------
#
# What boxes send each other (docs/box-to-box-exchange.md). The engine's
# definition is object_exchange.validate_envelope; the schema says the same
# shape in a form another engine can read. Checks that need computation are
# the engine's alone and listed below: the schema must not pretend to them.

def envelope_engine_refuses(envelope) -> list[str] | None:
    try:
        object_exchange.validate_envelope(copy.deepcopy(envelope))
    except object_exchange.EnvelopeError as exc:
        return list(exc.problems)
    return None


def _line(**keys):
    return {"line_id": "1", "description": "Widget", "quantity": "12", "unit_code": "H87",
            "unit_price_minor": 1850, "line_extension_minor": 22200, **keys}


_PRICED_BODY = {
    "number": "INV-77", "issue_date": "2026-12-03", "due_date": "2027-01-02", "currency": "EUR",
    "lines": [_line(tax_rate_bps=0)],
    "totals": {"line_extension_minor": 22200, "tax_minor": 0, "payable_minor": 22200},
}
_REMITTANCE_BODY = {"currency": "EUR", "paid_minor": 100, "paid_on": "2026-12-05",
                    "payment_reference": "RF18539007547034",
                    "settles": [{"document_id": "inv-1", "amount_minor": 100}]}
_RECEIPT_BODY = {"received_on": "2026-12-05",
                 "lines": [{"line_id": "1", "description": "Widget", "quantity_received": "3",
                            "quantity_rejected": "1", "unit_code": "H87"}]}
_REFUSAL_BODY = {"document_id": "doc-9", "envelope_sha256": "a" * 64, "code": "not_ours", "reason": "Not ours."}
BODIES = {
    "purchase_order": _PRICED_BODY,
    "order_confirmation": {**_PRICED_BODY, "response": "amended",
                           "lines": [_line(ref_line_id="1", line_status="changed")]},
    "invoice": _PRICED_BODY,
    "credit_note": _PRICED_BODY,
    "remittance": _REMITTANCE_BODY,
    "receipt": _RECEIPT_BODY,
    "connection_request": {"note": "Please connect."},
    "connection_accept": {},
    "connection_end": {"reason": "Ending the account."},
    "document_refusal": _REFUSAL_BODY,
}


def _envelope(doc_type="invoice", body=None, **keys):
    envelope = {
        "dron_document": "0.1", "id": "doc-1", "type": doc_type, "sender": "supplier.example",
        "recipient": "shop.example", "created_at": "2026-12-03T09:30:00Z",
        "refs": [{"id": "doc-91ab", "type": "purchase_order"}],
        "body": copy.deepcopy(BODIES[doc_type] if body is None else body),
    }
    envelope.update(keys)
    return envelope


def _body_with(doc_type="invoice", **keys):
    return _envelope(doc_type, {**copy.deepcopy(BODIES[doc_type]), **keys})


def _without(doc_type, *names):
    return _envelope(doc_type, {k: v for k, v in copy.deepcopy(BODIES[doc_type]).items() if k not in names})


def test_every_document_type_the_engine_reads_has_a_body_the_schema_reads():
    types = object_exchange.DOCUMENT_TYPES + object_exchange.CONTROL_TYPES
    assert set(BODIES) == set(types)
    assert set(VALIDATOR.document(DOCUMENT_SCHEMA)["properties"]["type"]["enum"]) == set(types)
    assert object_exchange.DRON_DOCUMENT_VERSION == VALIDATOR.document(DOCUMENT_SCHEMA)["properties"]["dron_document"]["const"]


@pytest.mark.parametrize("doc_type", sorted(BODIES))
def test_an_envelope_of_each_type_is_accepted_by_the_engine_and_the_schema(doc_type):
    envelope = _envelope(doc_type)
    assert envelope_engine_refuses(envelope) is None
    assert not schema_errors(envelope, DOCUMENT_SCHEMA)
    bare = {k: v for k, v in envelope.items() if k != "refs"}
    assert envelope_engine_refuses(bare) is None and not schema_errors(bare, DOCUMENT_SCHEMA)


def _documented_envelopes():
    for document in _json_blocks(ROOT / "docs" / "box-to-box-exchange.md"):
        if isinstance(document, dict) and "dron_document" in document:
            yield document


def test_the_envelope_the_docs_print_for_the_built_format_validates():
    built = [d for d in _documented_envelopes() if "sender" in d]
    assert len(built) == 1
    assert envelope_engine_refuses(built[0]) is None
    assert not schema_errors(built[0], DOCUMENT_SCHEMA)


def test_the_proposal_the_docs_print_as_illustrative_is_refused_by_both():
    """Section 3 of the design page shows an early proposal (type "order",
    from, to, issued_at), marked illustrative; it is not the built format."""
    proposal = [d for d in _documented_envelopes() if "sender" not in d]
    assert len(proposal) == 1
    assert envelope_engine_refuses(proposal[0])
    assert schema_errors(proposal[0], DOCUMENT_SCHEMA)


def test_the_documented_line_and_totals_keys_are_the_ones_the_schema_names():
    document = VALIDATOR.document(DOCUMENT_SCHEMA)["$defs"]
    assert {"line_id", "description", "quantity", "unit_code", "unit_price_minor", "line_extension_minor",
            "tax_rate_bps", "ref_line_id", "line_status"} == set(document["line"]["properties"])
    assert {"line_extension_minor", "charge_minor", "tax_minor", "payable_minor"} == set(
        document["pricedBody"]["properties"]["totals"]["properties"])


ENVELOPE_BOTH_REFUSE = [
    ("not an object", []),
    ("another dron_document version", _envelope(dron_document="0.2")),
    ("no dron_document", {k: v for k, v in _envelope().items() if k != "dron_document"}),
    ("an empty id", _envelope(id="")),
    ("an id of 129 characters", _envelope(id="a" * 129)),
    ("an id with a space", _envelope(id="doc 1")),
    ("a type that is not one", _envelope(type="order")),
    ("a sender in capitals", _envelope(sender="Supplier.example")),
    ("a sender that is an IP address", _envelope(sender="10.0.0.1")),
    ("a sender that is a bare host", _envelope(sender="localhost")),
    ("a recipient with an empty label", _envelope(recipient="a..example")),
    ("a created_at that is a date", _envelope(created_at="2026-12-03")),
    ("a created_at with an offset", _envelope(created_at="2026-12-03T09:30:00+00:00")),
    ("a created_at in month 13", _envelope(created_at="2026-13-03T09:30:00Z")),
    ("refs as an object", _envelope(refs={})),
    ("a ref to a control message", _envelope(refs=[{"id": "x", "type": "connection_end"}])),
    ("a ref with no id", _envelope(refs=[{"type": "invoice"}])),
    ("a body that is a list", _envelope(body=[])),
    ("no body", {k: v for k, v in _envelope().items() if k != "body"}),
    ("a key the envelope does not define", _envelope(signature="x")),
    ("an invoice with no number", _without("invoice", "number")),
    ("an invoice with a blank number", _body_with(number="  ")),
    ("an issue date that is not YYYY-MM-DD", _body_with(issue_date="12/03/2026")),
    ("a due date that is not YYYY-MM-DD", _body_with(due_date="soon")),
    ("a currency that is not three capitals", _body_with(currency="euro")),
    ("no lines", _body_with(lines=[])),
    ("a line that is text", _body_with(lines=["x"])),
    ("a line with an empty id", _body_with(lines=[_line(line_id="")])),
    ("a line with a blank description", _body_with(lines=[_line(description=" ")])),
    ("a quantity that is a number", _body_with(lines=[_line(quantity=12)])),
    ("a quantity that is NaN", _body_with(lines=[_line(quantity="NaN")])),
    ("a quantity that is blank", _body_with(lines=[_line(quantity="")])),
    ("a unit code in lower case", _body_with(lines=[_line(unit_code="h87")])),
    ("a unit code of four characters", _body_with(lines=[_line(unit_code="ABCD")])),
    ("a ref_line_id that is empty", _body_with(lines=[_line(ref_line_id="")])),
    ("a line_status that is not one", _body_with(lines=[_line(line_status="ok")])),
    ("a unit price that is text", _body_with(lines=[_line(unit_price_minor="1850")])),
    ("a unit price that is true", _body_with(lines=[_line(unit_price_minor=True)])),
    ("no unit price", _body_with(lines=[{k: v for k, v in _line().items() if k != "unit_price_minor"}])),
    ("a tax rate that is a fraction", _body_with(lines=[_line(tax_rate_bps=1.5)])),
    ("no totals", _without("invoice", "totals")),
    ("a total that is text", _body_with(totals={"line_extension_minor": "1", "tax_minor": 0, "payable_minor": 1})),
    ("totals missing payable_minor", _body_with(totals={"line_extension_minor": 1, "tax_minor": 0})),
    ("a confirmation with no response", _without("order_confirmation", "response")),
    ("a confirmation response that is not one", _body_with("order_confirmation", response="maybe")),
    ("a remittance with no settles", _body_with("remittance", settles=[])),
    ("a settles item with no document id", _body_with("remittance", settles=[{"amount_minor": 100}])),
    ("a settled amount that is text", _body_with("remittance", settles=[{"document_id": "i", "amount_minor": "100"}])),
    ("a paid_on that is not a date", _body_with("remittance", paid_on="x")),
    ("a remittance in no currency", _without("remittance", "currency")),
    ("a receipt with no lines", _body_with("receipt", lines=[])),
    ("a receipt with no date", _without("receipt", "received_on")),
    ("a received quantity that is a number",
     _body_with("receipt", lines=[{"line_id": "1", "description": "W", "quantity_received": 3}])),
    ("a connection_end reason that is a number", _body_with("connection_end", reason=5)),
    ("a refusal with no document id", _without("document_refusal", "document_id")),
    ("a refusal hash in capitals", _body_with("document_refusal", envelope_sha256="A" * 64)),
    ("a refusal hash of 63 digits", _body_with("document_refusal", envelope_sha256="a" * 63)),
    ("a refusal with a blank reason", _body_with("document_refusal", reason=" ")),
]

# (label, envelope, why) the engine refuses and a schema cannot, because the
# answer needs computation, or because JSON Schema reads the value differently.
ENVELOPE_ENGINE_ONLY = [
    ("a remittance that does not add up", _body_with("remittance", paid_minor=99),
     "needs a sum over an array"),
    ("two lines with one id", _body_with(lines=[_line(), _line()]), "needs uniqueness by a key of the items"),
    ("a created_at that is not a day in the calendar", _envelope(created_at="2026-02-30T00:00:00Z"),
     "needs the calendar"),
    ("a price written as a float", _body_with(lines=[_line(unit_price_minor=1850.0)]),
     "JSON Schema's integer includes 1850.0; the engine, and the canonical form every signature covers, refuse any float"),
]

# (label, envelope, why) the engine accepts and the schema refuses. In each the
# schema is right.
ENVELOPE_SCHEMA_STRICTER = [
    ("a quantity written with an underscore", _body_with(lines=[_line(quantity="1_0")]),
     "Python's Decimal reads '1_0' as 10; no other engine will"),
    ("a unit code that is a number", _body_with(lines=[_line(unit_code=5)]),
     "the engine tests str(5); the code is text"),
    ("charge_minor as text", _body_with(totals={"line_extension_minor": 1, "tax_minor": 0, "payable_minor": 1,
                                               "charge_minor": "1"}),
     "documented as minor units; the engine does not look"),
    ("payment_reference as a number", _body_with("remittance", payment_reference=5),
     "documented as text; the engine does not look"),
    ("quantity_rejected as a number",
     _body_with("receipt", lines=[{"line_id": "1", "description": "W", "quantity_received": "3", "quantity_rejected": 1}]),
     "documented as a decimal string; the engine does not look"),
    ("a refusal code that is a number", _body_with("document_refusal", code=4),
     "documented as text; the engine does not look"),
]

# What no schema can say about a document, written down so nobody expects it:
ENVELOPE_CHECKS_ONLY_THE_ENGINE_MAKES = (
    "the detached signature over the canonical bytes (Ed25519)",
    "the canonical bytes themselves (sorted keys, no floats, ASCII object keys)",
    "the SHA-256 of the envelope a delivery or a refusal names",
    "the delivery's clock window",
    "whether the sender is a pinned partner and may send this type",
    "whether the documents in refs and settles are known to this box",
)


@pytest.mark.parametrize("label,envelope", ENVELOPE_BOTH_REFUSE, ids=[c[0] for c in ENVELOPE_BOTH_REFUSE])
def test_an_envelope_the_engine_refuses_is_refused_by_the_schema_too(label, envelope):
    assert envelope_engine_refuses(envelope), "the engine accepts this now: move it"
    assert schema_errors(envelope, DOCUMENT_SCHEMA)


@pytest.mark.parametrize("label,envelope,why", ENVELOPE_ENGINE_ONLY, ids=[c[0] for c in ENVELOPE_ENGINE_ONLY])
def test_what_only_the_engine_can_judge_in_an_envelope_is_listed(label, envelope, why):
    assert envelope_engine_refuses(envelope), "the engine accepts this now"
    assert not schema_errors(envelope, DOCUMENT_SCHEMA), "the schema refuses this now: move it to the refused list"


@pytest.mark.parametrize("label,envelope,why", ENVELOPE_SCHEMA_STRICTER, ids=[c[0] for c in ENVELOPE_SCHEMA_STRICTER])
def test_where_the_engine_reads_an_envelope_more_loosely_than_the_schema_the_schema_is_right(label, envelope, why):
    assert envelope_engine_refuses(envelope) is None, "the engine refuses this now: move it to the refused list"
    assert schema_errors(envelope, DOCUMENT_SCHEMA)


def test_a_float_in_a_document_has_no_canonical_form_so_it_could_never_be_signed():
    envelope = _body_with(lines=[_line(unit_price_minor=1850.0)])
    with pytest.raises(object_exchange.CanonicalError):
        object_exchange.canonical(envelope)


def test_an_envelope_key_outside_ascii_has_no_canonical_form():
    envelope = _body_with(note="x")
    envelope["body"]["n\u00e4me"] = 1
    assert not schema_errors(envelope, DOCUMENT_SCHEMA), "keys beyond those defined are allowed in a body"
    with pytest.raises(object_exchange.CanonicalError):
        object_exchange.canonical(envelope)


def test_the_checks_only_the_engine_makes_are_written_down():
    assert len(ENVELOPE_CHECKS_ONLY_THE_ENGINE_MAKES) >= 5
    text = (ROOT / "docs" / "dron.md").read_text(encoding="utf-8")
    assert "dron-document.schema.json" in text


# --- the editor mechanism ---------------------------------------------------

def test_a_dollar_schema_key_is_tolerated_by_every_loader_for_every_shipped_file_kind():
    """Pointing an editor at the schema must never break an install. Tried on
    one real file of each kind, through the real loaders."""
    schema_path = next(PACKAGES.glob("app-notes/schemas/*.json"))
    manifest = PACKAGES / "app-notes" / "dbbasic-package.json"
    rules = next(PACKAGES.glob("app-notes/permissions/*.json"))

    collection = json.loads(schema_path.read_text())
    collection["$schema"] = "../../../dron/dron-collection.schema.json"
    normalized = object_schemas.normalize_schema(schema_path.stem, collection)
    assert "$schema" not in normalized, "normalization drops the key; the file on disk is unchanged"

    package = json.loads(manifest.read_text())
    package["$schema"] = "../../dron/dron-package.schema.json"
    assert package_loader_refuses(package, package_id="app-notes") is None

    permissions = json.loads(rules.read_text())
    permissions["$schema"] = "../../../dron/dron-permissions.schema.json"
    assert permissions_loader_refuses(permissions) is None

    for payload, schema_file in ((collection, COLLECTION_SCHEMA), (package, PACKAGE_SCHEMA),
                                 (permissions, PERMISSIONS_SCHEMA)):
        assert not schema_errors(payload, schema_file)


def test_the_documented_editor_mappings_match_the_files_on_disk():
    """docs/package-authoring.md tells an editor which schema covers which
    file; the globs it prints must select the files this test validates."""
    text = (ROOT / "docs" / "package-authoring.md").read_text(encoding="utf-8")
    for needle in ("dron/dron-collection.schema.json", "dron/dron-package.schema.json",
                   "dron/dron-permissions.schema.json"):
        assert needle in text
    for glob in ("packages/*/schemas/*.json", "packages/*/dbbasic-package.json",
                 "packages/*/permissions/*.json"):
        assert glob in text
