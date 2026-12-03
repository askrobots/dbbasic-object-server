"""A package declaration DRON refuses is refused at install, by name, before anything is written.

tests/test_dron_schema.py compares the loaders with the JSON Schema case by
case. This file pins what an author sees when the loader refuses: the file, the
key path, what was wrong and the DRON spelling where there is one, and that a
refused install leaves the server exactly as it was. The cases are the ones
that used to install cleanly and do something other than what they said (task
"Loaders refuse what DRON refuses"; docs/dron.md, "Known gaps in 0.1").
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_packages

GOOD_RULE = {"effect": "allow", "principal": "registered", "actions": ["read"],
             "collection": "widgets", "row_filter": {"owner_id": "$user_id"}, "reason": "own rows"}


def _write_package(root: Path, *, rules=None, schema=None, manifest_extra=None) -> None:
    package = root / "widgets"
    (package / "permissions").mkdir(parents=True)
    (package / "schemas").mkdir()
    (package / "objects" / "site").mkdir(parents=True)
    (package / "objects" / "site" / "widgets.py").write_text("def GET(request):\n    return {}\n")
    (package / "permissions" / "rules.json").write_text(json.dumps(
        rules if rules is not None else {"rules": [GOOD_RULE]}))
    (package / "schemas" / "widgets.json").write_text(json.dumps(
        schema if schema is not None else {"name": "widgets", "fields": [{"name": "id"}, {"name": "note"}]}))
    manifest = {
        "id": "widgets", "name": "Widgets", "version": "0.1.0",
        "objects": [{"id": "site_widgets", "path": "objects/site/widgets.py"}],
        "schemas": [{"collection": "widgets", "path": "schemas/widgets.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
        **(manifest_extra or {}),
    }
    (package / object_packages.MANIFEST_FILE).write_text(json.dumps(manifest))


def _snapshot(*roots: Path) -> dict[str, bytes]:
    return {
        str(path): path.read_bytes()
        for root in roots if root.exists()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def _refused_install(tmp_path: Path, **package) -> str:
    """Install a package that must be refused; return the refusal and check nothing changed."""
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages, **package)
    before = _snapshot(data, objects)
    with pytest.raises((object_packages.PackageInstallError, ValueError)) as refused:
        object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    assert _snapshot(data, objects) == before, "a refused install wrote something"
    return str(refused.value)


def _refused_install_and_dry_run(tmp_path: Path, **package) -> str:
    """The install refuses, and the dry run (what an operator reads first)
    reports the same reason without writing anything."""
    (tmp_path / "install").mkdir()
    message = _refused_install(tmp_path / "install", **package)
    packages, data = tmp_path / "plan" / "packages", tmp_path / "plan" / "data"
    _write_package(packages, **package)
    plan = object_packages.dry_run_package("widgets", root=packages, base_dir=data, object_roots=[tmp_path / "plan"])
    assert not plan["safe_to_install"]
    assert message in plan["warnings"], plan["warnings"]
    assert not data.exists(), "a dry run wrote something"
    return message


def test_the_good_package_installs(tmp_path):
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages)
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    assert (data / "schemas" / "widgets.json").is_file()


# --- permission rules --------------------------------------------------------

@pytest.mark.parametrize("change,expected", [
    # The worst case: the filter was dropped and the allow covered every row.
    ({"row_filtr": {"owner_id": "$user_id"}}, "rule 2: unknown key 'row_filtr' (did you mean 'row_filter'?)"),
    ({"principal": "admin"}, "did you mean 'role:admin'?"),
    ({"principal": "regsitered"}, "did you mean 'registered'?"),
    ({"actions": ["raed"]}, "actions: 'raed' is not an action (did you mean 'read'?)"),
    ({"actions": ["read", "read"]}, "listed twice"),
    ({"effect": "Allow"}, "DRON spells it 'allow'"),
    ({"row_filter": {"owner_id": "$userid"}}, "row_filter.owner_id: '$userid' is not a $-variable (did you mean '$user_id'?)"),
    ({"row_filter": {"is_public": True}}, 'write "true"'),
    ({"row_filter": {"status": {"op": "like", "value": "x"}}}, "op 'like' is not one of"),
    ({"row_filter": {"status": {"op": "eq"}}}, "op 'eq' needs a value"),
    ({"row_filter": {"status": {"op": "eq", "value": None}}}, "matches no row"),
    ({"row_filter": {"status": {"op": "in", "vlaue": ["a"]}}}, "unknown key 'vlaue' (did you mean 'value'?)"),
    ({"row_filter": {"status": ["a", "b"]}}, '{"op": "in"'),
    ({"collection": 5}, "collection 5 is not a name"),
    ({"expires_at": "tomorrow"}, "expires_at 'tomorrow' is not an ISO-8601"),
])
def test_a_rule_dron_refuses_refuses_the_install_and_says_where(tmp_path, change, expected):
    rules = {"rules": [GOOD_RULE, {**GOOD_RULE, **change}]}
    if "row_filtr" in change:
        del rules["rules"][1]["row_filter"]
    message = _refused_install(tmp_path, rules=rules)
    assert "permissions/rules.json" in message
    assert "rule 2" in message
    assert expected in message


def test_a_retracted_rule_is_held_to_the_same_language(tmp_path):
    message = _refused_install(tmp_path, rules={"rules": [GOOD_RULE], "retracted": [{**GOOD_RULE, "because": "x"}]})
    assert "permissions/rules.json retracted rule 1: unknown key 'because'" in message


def test_a_misspelt_retracted_section_refuses_rather_than_withdrawing_nothing(tmp_path):
    message = _refused_install(tmp_path, rules={"rules": [GOOD_RULE], "retracted_rules": []})
    assert "unknown key 'retracted_rules' (did you mean 'retracted'?)" in message


def test_a_bare_list_of_rules_is_refused(tmp_path):
    assert "an object with a rules list" in _refused_install(tmp_path, rules=[GOOD_RULE])


def test_every_variable_operator_and_principal_dron_defines_is_accepted(tmp_path):
    """The other half: tightening must not refuse anything the language has."""
    import object_permissions

    for variable in sorted(object_permissions.FILTER_VARIABLES):
        object_permissions.check_rule_declaration({**GOOD_RULE, "row_filter": {"x": variable}})
    for op in sorted(object_permissions.FILTER_OPERATORS):
        value = ["a", 1] if op == "in" else "a"
        object_permissions.check_rule_declaration({**GOOD_RULE, "row_filter": {"x": {"op": op, "value": value}}})
    object_permissions.check_rule_declaration({**GOOD_RULE, "row_filter": {"x": {"op": "ne", "value": None}}})
    object_permissions.check_rule_declaration({**GOOD_RULE, "row_filter": {"x": {"op": "in", "value": "$accessible_projects"}}})
    for principal in ("public", "registered", "owner", "role:a", "user:1", "account:b", "subscription:pro"):
        object_permissions.check_rule_declaration({**GOOD_RULE, "principal": principal})
    object_permissions.check_rule_declaration({**GOOD_RULE, "effect": "deny", "principal": "owner_fallback"})
    for action in sorted(object_permissions.RULE_ACTIONS):
        object_permissions.check_rule_declaration({**GOOD_RULE, "actions": [action]})


# --- collection schemas ------------------------------------------------------

def _schema_with(field=None, **root):
    fields = [{"name": "id"}, {"name": "note", **(field or {})}]
    return {"name": "widgets", "fields": fields, **root}


@pytest.mark.parametrize("schema,expected", [
    (_schema_with(colour="red"), "widgets: unknown key 'colour'"),
    (_schema_with(titel="Widgets"), "unknown key 'titel' (did you mean 'title'?)"),
    (_schema_with({"requird": True}), "widgets: field 'note': unknown key 'requird' (did you mean 'required'?)"),
    # A dead key: the limit is validation.max_length.
    (_schema_with({"maxlength": 8}), "field 'note': unknown key 'maxlength'"),
    (_schema_with({"validation": {"max_lenght": 8}}),
     "field 'note' validation: unknown key 'max_lenght' (did you mean 'max_length'?)"),
    (_schema_with(views={"list_mode": "board", "colums": ["note"]}), "widgets: views: unknown key 'colums'"),
    (_schema_with(views={"board": {"group_by": "note"}}), "views.board: unknown key 'group_by'"),
    (_schema_with(hooks={"before_wirte": "hook_widgets"}),
     "hooks: unknown key 'before_wirte' (did you mean 'before_write'?)"),
    (_schema_with({"relation": {"collection": "gadgets", "display": "name"}}),
     "field 'note' relation: unknown key 'display'"),
])
def test_a_schema_key_dron_does_not_define_refuses_the_install_and_says_where(tmp_path, schema, expected):
    message = _refused_install(tmp_path, schema=schema)
    assert "schemas/widgets.json" in message
    assert expected in message


@pytest.mark.parametrize("field,spelling", [
    ({"readonly": True}, "write read_only instead"),
    ({"readOnly": True}, "write read_only instead"),
    ({"computed": True}, 'write "type": "computed" instead'),
    ({"validation": {"regex": "a+"}}, "write pattern instead"),
    ({"validation": {"required": True}}, 'write "required": true on the field instead'),
    ({"validation": {"choices": ["a"]}}, 'write "type": "enum" with an "enum" list on the field instead'),
    ({"validation": {"in": ["a"]}}, 'write "type": "enum" with an "enum" list on the field instead'),
])
def test_an_engine_synonym_is_refused_with_the_dron_spelling(tmp_path, field, spelling):
    message = _refused_install(tmp_path, schema=_schema_with(field))
    assert "is not DRON" in message and spelling in message


def test_a_refused_upgrade_leaves_the_installed_version_exactly_as_it_was(tmp_path):
    """The case a deployed box meets: v1 is installed, v2 carries a mistake."""
    import shutil

    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages)
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    before = _snapshot(data, objects)
    shutil.rmtree(packages / "widgets")
    _write_package(packages, schema=_schema_with({"requird": True}),
                   rules={"rules": [{**GOOD_RULE, "row_filtr": {}}]})
    with pytest.raises(object_packages.PackageInstallError, match="requird"):
        object_packages.install_package("widgets", root=packages, base_dir=data,
                                        object_roots=[objects], allow_replace=True)
    assert _snapshot(data, objects) == before


def test_a_dry_run_reports_the_schema_refusal(tmp_path):
    packages, data = tmp_path / "packages", tmp_path / "data"
    _write_package(packages, schema=_schema_with({"maxlength": 8}))
    plan = object_packages.dry_run_package("widgets", root=packages, base_dir=data, object_roots=[tmp_path])
    assert not plan["safe_to_install"]
    assert any("unknown key 'maxlength'" in warning for warning in plan["warnings"])


# --- the manifest ------------------------------------------------------------

@pytest.mark.parametrize("extra,expected", [
    # A misspelt section used to ship nothing and install cleanly.
    ({"schedule": [{"id": "n", "object_id": "site_widgets", "schedule": "10 6 * * *"}]},
     "dbbasic-package.json: unknown section 'schedule' (did you mean 'schedules'?)"),
    ({"permisions": [{"path": "permissions/rules.json"}]}, "unknown section 'permisions' (did you mean 'permissions'?)"),
    ({"nav": [{"id": "w", "label": "W", "path": "/w", "surfce": "admin"}]},
     "dbbasic-package.json nav entry 1: unknown key 'surfce' (did you mean 'surface'?)"),
    ({"schedules": [{"id": "n", "object_id": "site_widgets", "cron": "10 6 * * *"}]},
     "schedules entry 1: unknown key 'cron'"),
])
def test_a_manifest_key_dron_does_not_define_refuses_the_install_and_says_where(tmp_path, extra, expected):
    assert expected in _refused_install(tmp_path, manifest_extra=extra)


# --- manifest values the schema refuses and the loader used to read as absent ---

_NAV = {"id": "w", "label": "W", "path": "/w"}
_ATT = {"id": "a", "label": "A", "path": "/a", "collection": "widgets", "where": {"status": "draft"}}
_PROVIDER = {"id": "p", "label": "P", "path": "/p", "object_id": "site_widgets"}
_SCHED = {"id": "n", "object_id": "site_widgets", "schedule": "10 6 * * *"}


def _refused_manifest(tmp_path: Path, **package) -> str:
    """A manifest refusal stops the dry run the same way it stops the install
    (the manifest is read before any plan is made); nothing is written."""
    (tmp_path / "install").mkdir()
    message = _refused_install(tmp_path / "install", **package)
    packages, data = tmp_path / "plan" / "packages", tmp_path / "plan" / "data"
    _write_package(packages, **package)
    with pytest.raises(object_packages.InvalidPackageManifestError) as refused:
        object_packages.dry_run_package("widgets", root=packages, base_dir=data, object_roots=[tmp_path / "plan"])
    assert str(refused.value) == message
    assert not data.exists(), "a dry run wrote something"
    return message


def _att(**keys):
    return {"attention": [{**_ATT, **keys}]}


@pytest.mark.parametrize("section", [
    "attention", "nav", "objects", "schemas", "seed", "permissions", "schedules", "connectors",
    "dependencies", "migrations",
])
def test_a_null_manifest_section_refuses_the_install(tmp_path, section):
    # Read as an empty list: the author wrote the section and got nothing.
    message = _refused_manifest(tmp_path, manifest_extra={section: None})
    assert f"dbbasic-package.json: {section} must be a list, not null" in message


@pytest.mark.parametrize("extra,expected", [
    ({"description": None}, "dbbasic-package.json: description must be text, not None"),
    ({"compatibility": None}, "dbbasic-package.json: compatibility must be an object, not null"),
    ({"compatibility": {"object_server": 1}}, "compatibility 'object_server' must be text such as '>=0.1', not 1"),
    ({"schedules": [{**_SCHED, "description": 5}]}, "schedules entry 1: description must be text, not 5"),
    ({"connectors": [{"collection": "widgets", "module": "objects/x.py", "entry": ""}]},
     "connectors entry 1: entry must not be blank"),
    ({"connectors": [{"collection": "widgets", "module": "objects/x.py", "entry": 3}]},
     "connectors entry 1: entry must be text, not 3"),
    ({"connectors": [{"collection": "widgets", "module": "objects/x.py", "entry": " run "}]},
     "connectors entry 1: entry ' run ' must be a function name"),
    ({"nav": [{**_NAV, "blurb": 5}]}, "nav entry 1: blurb must be text, not 5"),
    ({"nav": [{**_NAV, "group": None}]}, "nav entry 1: group must be text, not None"),
    ({"nav": [{**_NAV, "order": None}]}, "nav entry 1: order must be a whole number such as 10, not None"),
    ({"nav": [{**_NAV, "order": ""}]}, "nav entry 1: order must be a whole number such as 10, not ''"),
    ({"nav": [{**_NAV, "surface": None}]}, "nav entry 1: surface must be text, not None"),
    ({"nav": [{**_NAV, "surface": ""}]}, "nav entry 1: surface must not be blank"),
    (_att(group=3), "attention entry 1: group must be text, not 3"),
    (_att(nav_id=""), "attention entry 1: nav_id must not be blank"),
    (_att(nav_id=None), "attention entry 1: nav_id must be text, not None"),
    (_att(severity=None), "attention entry 1: severity must be text, not None"),
    (_att(severity=""), "attention entry 1: severity must not be blank"),
    (_att(severity="Urgent"), "attention entry 1: severity 'Urgent' is not DRON; write one of normal, warning, urgent"),
    ({"attention": [{**_PROVIDER, "reads": ""}]}, "attention entry 1: reads must be a list of collection names, not ''"),
    ({"attention": [{**_PROVIDER, "reads": None}]}, "attention entry 1: reads must be a list of collection names, not None"),
    (_att(detail=None), "attention entry 1: detail must be a part or a list of parts, not None"),
    (_att(detail=[]), "attention entry 1: detail must be a part or a list of parts, not []"),
    (_att(detail={}), "attention entry 1: detail must be a part or a list of parts, not {}"),
    (_att(detail=""), "attention entry 1: detail must be a part or a list of parts, not ''"),
    (_att(detail=[{"op": "sum", "field": "qty", "text": "{value}", "format": None}]),
     "attention entry 1: detail part 1: format must be one of integer, cents, dollars, hours, not None"),
    (_att(detail={"op": "count", "text": "n", "format": 0}),
     "detail part 1: format must be one of integer, cents, dollars, hours, not 0"),
    (_att(detail={"op": "count", "text": "n", "format": ""}),
     "detail part 1: format must be one of integer, cents, dollars, hours, not ''"),
    (_att(detail={"op": 0, "text": "n"}), "detail part 1: op must be text, one of count, sum, max_age_days, not 0"),
    (_att(where={"status": {"op": None, "value": "x"}}),
     "attention entry 1: where status: op None is not DRON; write one of eq, ne, in, gte, lte, gt, lt, older_than_days"),
    (_att(where={"status": {"op": "", "value": "x"}}), "where status: op '' is not DRON; write one of eq"),
    (_att(where={"status": {"op": 0, "value": "x"}}), "where status: op 0 is not DRON; write one of eq"),
    (_att(where={"status": {"value": "x"}}), "where status: a condition needs an op, one of eq, ne"),
    (_att(where={"status": "draft", "n": [{"op": "GT", "value": "1"}]}), "where n: op 'GT' is not DRON; write 'gt'"),
    (_att(detail={"op": "count", "text": "n", "where": {"owner_id": {"op": [], "value": "x"}}}),
     "detail part 1 where owner_id: op [] is not DRON; write one of eq"),
])
def test_a_manifest_value_the_schema_refuses_refuses_the_install_and_says_where(tmp_path, extra, expected):
    message = _refused_manifest(tmp_path, manifest_extra=extra)
    assert "dbbasic-package.json" in message
    assert expected in message


def test_the_manifest_values_dron_allows_still_install(tmp_path):
    extra = {
        "description": "", "compatibility": {"object_server": ">=0.1"}, "dependencies": [], "seed": [],
        "schedules": [{**_SCHED, "description": ""}],
        "nav": [{**_NAV, "blurb": "", "group": "", "order": 0, "surface": "hidden"}],
        "attention": [
            {**_ATT, "group": "", "severity": "urgent", "nav_id": "w",
             "where": {"status": {"op": "in", "value": ["a"]}, "age": {"op": "older_than_days", "value": 3}},
             "detail": [{"op": "count", "text": "n", "format": "integer"}]},
            {**_PROVIDER, "reads": []},
        ],
    }
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages, manifest_extra=extra)
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])


# --- values of the wrong type are refused, not coerced ------------------------

@pytest.mark.parametrize("schema,expected", [
    # bool("no") is True: this made the field required.
    (_schema_with({"required": "no"}), "field 'note': required must be true or false, not 'no'"),
    (_schema_with({"read_only": "yes"}), "field 'note': read_only must be true or false"),
    (_schema_with(version="3"), "version '3' must be a whole number"),
    (_schema_with(version=2.7), "version 2.7 must be a whole number"),
])
def test_a_schema_value_of_the_wrong_type_is_refused_not_coerced(tmp_path, schema, expected):
    assert expected in _refused_install(tmp_path, schema=schema)


@pytest.mark.parametrize("extra,expected", [
    ({"nav_optional": "no"}, "nav_optional must be true or false, not 'no'"),
    ({"description": 5}, "description must be text"),
])
def test_a_manifest_value_of_the_wrong_type_is_refused_not_coerced(tmp_path, extra, expected):
    assert expected in _refused_install(tmp_path, manifest_extra=extra)


def test_a_whole_number_version_written_as_a_float_still_loads():
    """JSON Schema's integer includes 2.0, so DRON does too."""
    import object_schemas

    assert object_schemas.normalize_declaration("widgets", _schema_with(version=2.0))["version"] == 2


# --- one spelling for each type and choice ------------------------------------

@pytest.mark.parametrize("field,expected", [
    ({"type": "INTEGER"}, "type 'INTEGER' is not DRON; write 'integer'"),
    ({"type": "Date"}, "type 'Date' is not DRON; write 'date'"),
    ({"type": "money"}, "unknown type 'money'"),
    ({"type": "integr"}, "unknown type 'integr' (did you mean 'integer'?)"),
    ({"type": "enum", "enum": {"values": ["a", "b"]}}, 'enum {"values": [...]} is not DRON; write the list itself'),
])
def test_a_field_type_or_enum_spelt_another_way_is_refused_with_the_dron_spelling(tmp_path, field, expected):
    message = _refused_install(tmp_path, schema=_schema_with(field))
    assert "field 'note'" in message and expected in message


@pytest.mark.parametrize("extra,expected", [
    ({"schedules": [{"id": "n", "object_id": "site_widgets", "schedule": "10 6 * * *", "type": "CRON"}]},
     "schedule n: type 'CRON' is not DRON; write 'cron'"),
    ({"schedules": [{"id": "n", "object_id": "site_widgets", "schedule": "10 6 * * *", "method": "post"}]},
     "schedule n: method 'post' is not DRON; write 'POST'"),
    ({"nav": [{"id": "w", "label": "W", "path": "/w", "surface": "Public"}]},
     "nav w: surface 'Public' is not DRON; write 'public'"),
])
def test_a_manifest_choice_spelt_another_way_is_refused_with_the_dron_spelling(tmp_path, extra, expected):
    assert expected in _refused_install(tmp_path, manifest_extra=extra)


def test_a_transition_guard_with_a_variable_that_is_not_one_is_refused(tmp_path):
    field = {"type": "enum", "enum": ["draft", "posted"],
             "transitions": {"draft": [{"to": "posted", "when": {"owner_id": "$userid"}}]}}
    message = _refused_install(tmp_path, schema=_schema_with(field))
    assert "field 'note' transitions['draft'] when.owner_id: '$userid' is not a $-variable" in message
    assert "(did you mean '$user_id'?)" in message


def test_a_capability_written_as_text_is_refused(tmp_path):
    message = _refused_install(tmp_path, schema=_schema_with(capabilities={"comments": "yes"}))
    assert "capabilities.comments must be true or false, not 'yes'" in message


def test_a_stored_schema_keeps_loading_with_a_key_dron_lacks():
    """The normalizer stays lenient: a box must not stop reading its own data
    over a key. Only a package declaration is held to DRON."""
    import object_schemas

    stored = object_schemas.normalize_schema("widgets", _schema_with({"readonly": True}))
    assert stored["fields"][1]["readonly"] is True
    assert object_schemas.normalize_schema("widgets", stored) == stored


# --- values DRON refuses that used to load and never apply (round 2) ------------
#
# Each of these installed cleanly and then either failed at the first write or
# render that touched it, or did nothing at all. Only a package declaration is
# held to them; a schema stored on a box keeps loading (the last test).

@pytest.mark.parametrize("validation,expected", [
    ({"min": "abc"}, "field 'note' validation: min must be a number such as 1 or 2.5, not 'abc'"),
    ({"max": "ten"}, "field 'note' validation: max must be a number such as 1 or 2.5, not 'ten'"),
    ({"min": ""}, "min must be a number"),
    ({"min": None}, "min must be a number such as 1 or 2.5, not None"),
    ({"max": True}, "max must be a number such as 1 or 2.5, not True"),
    ({"min": [1]}, "min must be a number"),
    ({"min": "1_000"}, "min must be a number"),
    ({"min": "inf"}, "min must be a number"),
])
def test_a_min_or_max_that_is_not_a_number_refuses_the_install_and_says_where(tmp_path, validation, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with({"validation": validation}))
    assert "schemas/widgets.json" in message and "widgets: " in message
    assert expected in message


@pytest.mark.parametrize("bound", [0, 1, -5, 2.5, "0", " 7 ", "2.5", "-1e3", "+.5", "3."])
def test_every_number_a_bound_may_be_written_as_is_accepted(bound):
    import object_schemas

    object_schemas.normalize_declaration(
        "widgets", _schema_with({"type": "number", "validation": {"min": bound, "max": bound}}))


def test_the_number_a_bound_may_be_written_as_is_the_one_the_schema_defines():
    """The loader's pattern is the schema's, so they cannot drift apart."""
    import object_schemas

    bound = json.loads((Path(object_schemas.__file__).parent / "dron" / "dron-collection.schema.json")
                       .read_text(encoding="utf-8"))["$defs"]["numericBound"]
    assert object_schemas._NUMERIC_BOUND_RE.pattern == bound["anyOf"][1]["pattern"]


@pytest.mark.parametrize("permissions,expected", [
    ({"default": "maybe"}, "field 'note' permissions.default: 'maybe' is not an access level; write edit, read or hidden"),
    ("maybe", "field 'note' permissions: 'maybe' is not an access level"),
    ({"owner": "hiden"}, "permissions.owner: 'hiden' is not an access level; write edit, read or hidden (did you mean 'hidden'?)"),
    ({"roles": {"sales": "deny"}}, "permissions.roles.sales: 'deny' is not DRON; write 'hidden'"),
    # The engine reads these spellings; DRON defines the three levels only.
    ({"owner": "readonly"}, "permissions.owner: 'readonly' is not DRON; write 'read'"),
    ({"default": "write"}, "permissions.default: 'write' is not DRON; write 'edit'"),
    ({"default": " Edit "}, "permissions.default: ' Edit ' is not DRON; write 'edit'"),
    ({"owner": {"access": "edit"}}, "permissions.owner: access must be edit, read or hidden, not {'access': 'edit'}"),
    ({"default": None}, "permissions.default: access must be edit, read or hidden, not None"),
    ({"roles": ["sales"]}, "permissions.roles: must be an object of role name to access level"),
    ({"edit": ["role:a", ""]}, "permissions.edit: a principal must be non-empty text"),
    (["edit"], "permissions must be an access level (edit, read or hidden) or an object"),
    (None, "permissions must be an access level (edit, read or hidden) or an object"),
])
def test_a_field_permission_level_that_is_not_one_refuses_the_install_and_says_where(tmp_path, permissions, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with({"permissions": permissions}))
    assert "schemas/widgets.json" in message and "widgets: field 'note' permissions" in message
    assert expected in message


@pytest.mark.parametrize("permissions", [
    "hidden",
    {},
    {"default": "hidden"},
    {"owner": "read", "role:moderator": "edit", "default": "hidden"},
    {"roles": {"sales": "hidden", "ops": "read"}, "default": "edit"},
    {"edit": ["role:admin", "user:7"], "hidden": ["public"]},
])
def test_every_field_permission_shape_dron_defines_is_accepted(permissions):
    import object_schemas

    object_schemas.normalize_declaration("widgets", _schema_with({"permissions": permissions}))


@pytest.mark.parametrize("relation,expected", [
    # Refused only when a record was written: "has an invalid collection".
    ({"display_field": "name"}, "field 'note' relation: no collection (name the collection the id must exist in, "
                                '{"collection": "projects"})'),
    ({}, "field 'note' relation: no collection"),
    ({"collection": "bad name!"}, "field 'note' relation: collection 'bad name!' is not a collection name"),
    ({"collection": ""}, "relation: collection '' is not a collection name"),
    ({"collection": 5}, "relation: collection 5 is not a collection name"),
    ({"collection": None, "display_field": "name"}, "relation: collection None is not a collection name"),
    ("bad name!", "field 'note' relation: collection 'bad name!' is not a collection name"),
    ("", "relation: collection '' is not a collection name"),
    (["gadgets"], "field 'note' relation must be a collection name or an object with a collection, not ['gadgets']"),
    (None, "relation must be a collection name or an object with a collection, not None"),
])
def test_a_relation_with_no_collection_refuses_the_install_and_says_where(tmp_path, relation, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with({"relation": relation}))
    assert "schemas/widgets.json" in message and "widgets: field 'note' relation" in message
    assert expected in message


@pytest.mark.parametrize("relation", [
    "gadgets",
    {"collection": "gadgets"},
    {"collection": "gadgets", "display_field": "name", "requires": "update"},
])
def test_every_relation_shape_dron_defines_is_accepted(relation):
    import object_schemas

    object_schemas.normalize_declaration("widgets", _schema_with({"relation": relation}))


GOOD_ROLLUP = {"collection": "gadgets", "fk_field": "widget_id", "op": "sum", "field": "cents"}


@pytest.mark.parametrize("field,expected", [
    # The formula was kept and never evaluated: the field stayed blank.
    ({"formula": "id + 1"},
     'field \'note\': formula is only evaluated on a field with "type": "computed", and this one is '
     "type 'text' (the default)"),
    ({"type": "integer", "formula": "id + 1"}, "formula is only evaluated on a field with \"type\": \"computed\", and this one is type 'integer'"),
    ({"type": "text", "rollup": GOOD_ROLLUP}, "field 'note': rollup is only evaluated on a field with \"type\": \"computed\", and this one is type 'text'"),
    ({"type": "enum", "enum": ["a"], "formula": "id"}, "type 'enum'"),
])
def test_a_formula_or_rollup_on_a_field_that_is_not_computed_refuses_the_install_and_says_where(tmp_path, field, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(field))
    assert "schemas/widgets.json" in message and "widgets: field 'note'" in message
    assert expected in message


def test_a_formula_or_rollup_on_a_computed_field_is_accepted():
    import object_schemas

    object_schemas.normalize_declaration("widgets", _schema_with({"type": "computed", "formula": 'id + "x"'}))
    object_schemas.normalize_declaration("widgets", _schema_with({"type": "computed", "rollup": GOOD_ROLLUP}))


def _rollup(**keys):
    rollup = {**GOOD_ROLLUP, **keys}
    return {"type": "computed", "rollup": {k: v for k, v in rollup.items() if v is not None}}


@pytest.mark.parametrize("field,expected", [
    # Skipped by the engine without a word: the field never computed.
    (_rollup(op="median"), "field 'note' rollup: op 'median' is not a rollup op; write one of avg, count, max, min or sum"),
    (_rollup(op="sun"), "op 'sun' is not a rollup op; write one of avg, count, max, min or sum (did you mean 'sum'?)"),
    (_rollup(op="Sum"), "field 'note' rollup: op 'Sum' is not DRON; write 'sum'"),
    (_rollup(op=5), "rollup: op 5 is not a rollup op"),
    (_rollup(op=None), "field 'note' rollup: no op (write one of avg, count, max, min or sum)"),
    # A sum with no field added up nothing and read 0 for ever.
    (_rollup(field=None), "field 'note' rollup: op 'sum' needs a field, the child field it aggregates (only count works without one)"),
    (_rollup(op="avg", field=None), "rollup: op 'avg' needs a field"),
    (_rollup(op="min", field=None), "rollup: op 'min' needs a field"),
    (_rollup(collection=None), "field 'note' rollup: no collection (the child collection to aggregate)"),
    (_rollup(fk_field=None), "field 'note' rollup: no fk_field (the child field that holds this record's id)"),
    ({"type": "computed", "rollup": "gadgets"}, "field 'note' rollup must be an object with collection, fk_field and op, not 'gadgets'"),
])
def test_a_rollup_that_could_never_compute_refuses_the_install_and_says_where(tmp_path, field, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(field))
    assert "schemas/widgets.json" in message and "widgets: field 'note' rollup" in message
    assert expected in message


def test_every_rollup_shape_dron_defines_is_accepted():
    import object_computed
    import object_schemas

    for op in object_computed.ROLLUP_OPS:
        object_schemas.normalize_declaration("widgets", _schema_with(_rollup(op=op)))
    # A count has nothing to read from the child rows, so it needs no field; a where narrows the children.
    object_schemas.normalize_declaration("widgets", _schema_with(_rollup(op="count", field=None, where={"status": "ok"})))


@pytest.mark.parametrize("hook,shown", [
    ("bad name!", "'bad name!'"),
    ("hook widgets", "'hook widgets'"),
    ("hook_widgets ", "'hook_widgets '"),       # the engine strips it; DRON's id has no spaces
    ("hooks/widgets.py", "'hooks/widgets.py'"),
    ("", "''"),
    ("h" * 65, "'" + "h" * 65 + "'"),
    (["hook_widgets"], "['hook_widgets']"),
    (None, "None"),
])
def test_a_hook_name_that_is_not_an_object_id_refuses_the_install_and_says_where(tmp_path, hook, shown):
    # It never resolved, and a declared hook that fails stops every public write.
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(hooks={"before_write": hook}))
    assert "schemas/widgets.json" in message
    assert (f"widgets: hooks.before_write {shown} is not an object id "
            "(letters, digits and underscores, 1 to 64 characters)") in message


def test_a_hook_name_that_is_an_object_id_is_accepted():
    import object_schemas

    for name in ("hook_widgets", "H", "u_7_x", "h" * 64):
        object_schemas.normalize_declaration("widgets", _schema_with(hooks={"before_write": name}))


@pytest.mark.parametrize("mode,shown,hint", [
    ("grid", "'grid'", ""),
    ("tabel", "'tabel'", " (did you mean 'table'?)"),
    ("Table", "'Table'", " (did you mean 'table'?)"),
    ("", "''", ""),
    (["table"], "['table']", ""),
    (None, "None", ""),
])
def test_a_list_mode_that_is_not_one_refuses_the_install_and_says_where(tmp_path, mode, shown, hint):
    # The list fell back to plain rows with a notice, so the view the author
    # described never appeared.
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(views={"list_mode": mode}))
    assert "schemas/widgets.json" in message
    assert (f"widgets: views.list_mode {shown} is not a list mode; write one of "
            f"table, board, tree, calendar, cards or feed{hint}") in message


def test_every_list_mode_dron_defines_is_accepted():
    import object_schemas

    for mode in ("table", "board", "tree", "calendar", "cards", "feed"):
        object_schemas.normalize_declaration("widgets", _schema_with(views={"list_mode": mode}))
    object_schemas.normalize_declaration("widgets", _schema_with(views={"list_fields": ["note"]}))


@pytest.mark.parametrize("rules,expected", [
    ({"min_length": -1}, "field 'note' validation: min_length must be a whole number of at least 0 such as 3, not -1"),
    ({"min_length": 2.5}, "validation: min_length must be a whole number of at least 0 such as 3, not 2.5"),
    ({"min_length": "3"}, "validation: min_length must be a whole number of at least 0 such as 3, not '3'"),
    ({"max_length": True}, "validation: max_length must be a whole number of at least 0 such as 3, not True"),
    ({"max_length": [20]}, "validation: max_length must be a whole number of at least 0 such as 3, not [20]"),
    ({"max_length": ""}, "validation: max_length must be a whole number of at least 0 such as 3, not ''"),
    ({"pattern": "("}, "field 'note' validation: pattern '(' is not a DRON regular expression: "
                       "the ( at position 0 is never closed. The dialect is in docs/dron.md, \"Regular expressions\""),
    ({"pattern": "[a-"}, "validation: pattern '[a-' is not a DRON regular expression: the [ at position 0 is never closed"),
    # Python's `re` compiles each of these; a second engine reads it differently or not at all.
    ({"pattern": "(?i)[a-z]+"}, "validation: pattern '(?i)[a-z]+' is not a DRON regular expression: an inline flag "
                                "((?i at position 0) is not in the dialect; write both cases, as in [Aa]"),
    ({"pattern": "(?<=a)b"}, "is not a DRON regular expression: a lookbehind ((?<= at position 0) is not in the dialect"),
    ({"pattern": "(?P<year>[0-9]{4})"}, "is not a DRON regular expression: a named group (position 0) is not in the dialect"),
    ({"pattern": "([a-z])\\1"}, "is not a DRON regular expression: a backreference (\\1 at position 7) is not in the dialect"),
    ({"pattern": "[a-z]++"}, "is not a DRON regular expression: a possessive quantifier (the + at position 6) is not in the dialect"),
    ({"pattern": "\\bword\\b"}, "is not a DRON regular expression: \\b (a word boundary) is not in the dialect (position 0)"),
    ({"pattern": "[a-z]+\\Z"}, "is not a DRON regular expression: \\Z is not in the dialect; write $ (position 6)"),
    ({"pattern": "{value}"}, "is not a DRON regular expression: the { at position 0 is not a count such as {2}, {2,} or {2,5}; "
                             "write \\{ for a literal {"),
    ({"pattern": 5}, "validation: pattern must be text holding a regular expression, not 5"),
])
def test_a_length_or_pattern_the_engine_would_misread_refuses_the_install_and_says_where(tmp_path, rules, expected):
    # Every write of the field was refused (an uncompilable pattern), the
    # value was cut or reinterpreted (2.5 read as 2, "3" as 3, True as 1), or
    # the pattern is outside the dialect two engines read alike
    # (tests/test_dron_regex.py has the whole table).
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with({"validation": rules}))
    assert "schemas/widgets.json" in message
    assert expected in message


@pytest.mark.parametrize("key,value", [
    ("exclusive_min", "1_0"), ("exclusive_max", "1_000"), ("exclusive_min", "0x10"), ("exclusive_max", "abc"),
])
def test_an_exclusive_bound_that_is_not_written_as_a_number_refuses_the_install(tmp_path, key, value):
    # Decimal("1_0") is 10, so the normalizer read what the schema refuses.
    message = _refused_install_and_dry_run(
        tmp_path, schema=_schema_with({"type": "integer", "validation": {key: value}}))
    assert f"field 'note' validation: {key} must be a number such as 1 or 2.5, not {value!r}" in message


def test_the_lengths_patterns_and_bounds_dron_defines_are_accepted():
    import object_schemas

    for rules in ({"min_length": 0, "max_length": 3}, {"max_length": 3.0}, {"pattern": r"^[a-z]+\d*$"}):
        object_schemas.normalize_declaration("widgets", _schema_with({"validation": rules}))
    object_schemas.normalize_declaration(
        "widgets", _schema_with({"type": "number", "validation": {"exclusive_min": " 0 ", "exclusive_max": "1e3"}}))


def _rollup_field(**keys):
    return {"type": "computed", "rollup": {**GOOD_ROLLUP, **keys}}


@pytest.mark.parametrize("field,expected", [
    ({**_rollup_field(), "formula": "id + 1"},
     "field 'note': has both a formula and a rollup; a computed field has one or the other"),
    (_rollup_field(collection="bad name!"),
     "field 'note' rollup: collection 'bad name!' is not a collection name (letters, digits and underscores, 1 to 64 characters); no such collection can exist"),
    (_rollup_field(collection=5), "rollup: collection 5 is not a collection name"),
    (_rollup_field(fk_field="1x"),
     "field 'note' rollup: fk_field '1x' is not a field name (letters, digits and underscores, not starting with a digit, 1 to 64 characters)"),
    (_rollup_field(field="a b"), "rollup: field 'a b' is not a field name"),
    (_rollup_field(where=["status"]),
     "field 'note' rollup: where must be an object of child field to the one value it must equal"),
    (_rollup_field(where="status=paid"), "rollup: where must be an object of child field"),
    (_rollup_field(where={"bad key": "x"}), "rollup: where field 'bad key' is not a field name"),
    (_rollup_field(where={"status": ["a", "b"]}),
     "field 'note' rollup: where.status must be one text, number or true/false value, not ['a', 'b']"),
    ({"relation": {"collection": "gadgets", "display_field": "full name"}},
     "field 'note' relation: display_field 'full name' is not a field name"),
    ({"relation": {"collection": "gadgets", "display_field": 5}},
     "field 'note' relation: display_field 5 is not a field name"),
])
def test_a_computed_or_relation_name_the_engine_could_never_look_up_refuses_the_install(tmp_path, field, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(field))
    assert "schemas/widgets.json" in message
    assert expected in message


def test_a_rollup_where_and_a_relation_display_field_dron_defines_are_accepted():
    import object_schemas

    object_schemas.normalize_declaration(
        "widgets", _schema_with(_rollup_field(where={"status": "paid", "settled": True, "n": 3})))
    object_schemas.normalize_declaration(
        "widgets", _schema_with({"relation": {"collection": "gadgets", "display_field": "full_name"}}))


@pytest.mark.parametrize("root,expected", [
    # `"hooks": "hook_x"` declared no hook and installed without a word.
    ({"hooks": "hook_widgets"},
     'widgets: hooks must be an object such as {"before_write": "hook_widgets"}, not \'hook_widgets\''),
    ({"views": "table"}, "widgets: views must be an object such as"),
    ({"search": ["note"]}, "widgets: search must be an object such as"),
    ({"capabilities": ["comments"]}, 'widgets: capabilities must be an object such as {"comments": true}, not [\'comments\']'),
    ({"ui": "compact"}, "widgets: ui must be an object such as {}, not 'compact'"),
    ({"blocks": "feed"}, "widgets: blocks must be an object"),
    ({"forms": "default"}, "widgets: forms must be an object"),
    ({"title": ["Widgets"]}, "widgets: title must be text, not ['Widgets']"),
    ({"description": None}, "widgets: description must be text, not None"),
    ({"forms": {"default": "x"}}, 'widgets: forms.default must be an object such as {"fields": ["name"]}, not \'x\''),
    ({"forms": {"default": {"fields": "note"}}},
     'widgets: forms.default.fields must be a list of field names such as ["name", "status"], not \'note\''),
    ({"search": {"fields": "note"}}, "widgets: search.fields must be a list of field names"),
    ({"search": {"fields": []}}, "widgets: search.fields must name at least one field"),
    ({"search": {"fields": ["a b"]}},
     "widgets: search.fields: 'a b' is not a field name (letters, digits and underscores, not starting with a digit, 1 to 64 characters)"),
    ({"search": {"fields": ["note"], "result_fields": "id"}}, "widgets: search.result_fields must be a list of field names"),
    ({"views": {"list_fields": "note"}}, "widgets: views.list_fields must be a list of field names such as"),
    ({"views": {"detail_fields": {"a": 1}}}, "widgets: views.detail_fields must be a list"),
    ({"views": {"filter_fields": [3]}}, "widgets: views.filter_fields: 3 is not a field name"),
    ({"views": {"board": "status"}}, "widgets: views.board must be an object, not 'status'"),
    ({"views": {"board": {"group_field": "a b"}}}, "widgets: views.board: group_field 'a b' is not a field name"),
    ({"views": {"calendar": {"date_field": ""}}}, "widgets: views.calendar: date_field '' is not a field name"),
    ({"views": {"related": "gadgets"}}, "widgets: views.related must be a list of"),
    ({"views": {"related": ["gadgets"]}}, "widgets: views.related[0] must be an object with collection and fk_field"),
    ({"views": {"related": [{"collection": "gadgets"}]}}, "widgets: views.related[0]: no fk_field"),
    ({"views": {"related": [{"collection": "bad name", "fk_field": "w"}]}},
     "widgets: views.related[0]: collection 'bad name' is not a collection name"),
    ({"views": {"related": [{"collection": "gadgets", "fk_field": "a b"}]}},
     "widgets: views.related[0]: fk_field 'a b' is not a field name"),
    ({"blocks": {"feed": "x"}}, "widgets: blocks.feed must be an object, not 'x'"),
    ({"blocks": {"feed": {"owner_field": "note"}}}, "widgets: blocks.feed: no time_field"),
    ({"blocks": {"feed": {"owner_field": "note", "time_field": "note", "summary_fields": "note"}}},
     "widgets: blocks.feed.summary_fields must be a list of field names"),
    ({"blocks": {"feed": {"owner_field": "note", "time_field": "note", "visibility_true_value": 1}}},
     "widgets: blocks.feed: visibility_true_value must be text, not 1"),
])
def test_a_section_of_the_wrong_shape_refuses_the_install_and_says_where(tmp_path, root, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(**root))
    assert "schemas/widgets.json" in message
    assert expected in message


def test_every_section_shape_dron_defines_is_accepted():
    import object_schemas

    object_schemas.normalize_declaration("widgets", _schema_with(
        title="Widgets", description="Things.", hooks={"before_write": "hook_widgets"}, ui={"icon": "box"},
        capabilities={"comments": True}, search={"fields": ["note"], "result_fields": ["id"]},
        forms={"default": {"fields": ["note"]}, "wide": {"fields": ["note"], "columns": 2}},
        views={"list_mode": "board", "list_fields": ["note"], "board": {"group_field": "note"},
               "tree": {"parent_field": "note"}, "calendar": {"date_field": "note"},
               "related": [{"collection": "gadgets", "fk_field": "widget_id"}]},
        blocks={"feed": {"owner_field": "note", "time_field": "note", "visibility_true_value": "yes",
                         "summary_fields": ["note"], "link_field": "note"}}))


@pytest.mark.parametrize("field,expected", [
    ({"label": 5}, "widgets: field 'note': label must be text, not 5"),
    ({"label": ["Note"]}, "field 'note': label must be text, not ['Note']"),
    ({"help": 1}, "field 'note': help must be text, not 1"),
    ({"placeholder": None}, "field 'note': placeholder must be text, not None"),
    ({"description": {"a": 1}}, "field 'note': description must be text, not {'a': 1}"),
    ({"default": ["a"]},
     "field 'note': default must be one text, number or true/false value (or null), not ['a']"),
    ({"default": {"a": 1}}, "field 'note': default must be one text"),
    ({"ui": "wide"}, "field 'note': ui must be an object, not 'wide'"),
    ({"layout": []}, "field 'note': layout must be an object, not []"),
    ({"validation": "required"}, "field 'note': validation must be an object, not 'required'"),
    ({"enum": []}, "field 'note': enum must list at least one allowed value"),
    ({"enum": ["a", ["b"]]}, "field 'note': enum value ['b'] must be text, a number or true/false"),
    ({"enum": ["a", "a"]}, "field 'note': enum value 'a' is listed twice"),
    ({"store": "main"}, 'field \'note\': store must be "extra" (the only value DRON defines), not \'main\''),
    ({"visible_when": "status"},
     'field \'note\' visible_when must be an object such as {"field": "kind", "equals": "asset"}, not \'status\''),
    ({"visible_when": {"equals": "x"}},
     "field 'note' visible_when: no field (the field whose value decides whether this one shows)"),
    ({"visible_when": {"field": "a b", "equals": "x"}}, "field 'note' visible_when: field 'a b' is not a field name"),
    ({"visible_when": {"field": "id", "equals": 1}}, "field 'note' visible_when: equals must be text, not 1"),
    ({"visible_when": {"field": "id", "in": "a"}}, "field 'note' visible_when: in must be a list of text values, not 'a'"),
])
def test_a_field_value_of_the_wrong_kind_refuses_the_install_and_says_where(tmp_path, field, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(field))
    assert "schemas/widgets.json" in message
    assert expected in message


def test_the_field_values_dron_defines_are_accepted():
    import object_schemas

    for field in (
        {"label": "Note", "help": "h", "placeholder": "p", "description": "d"},
        {"default": "x"}, {"default": 3}, {"default": True}, {"default": None},
        {"ui": {"rows": 4}, "layout": {"width": "half"}, "validation": {}},
        {"enum": ["a", 2, True], "type": "enum"}, {"store": "extra"},
        {"visible_when": {"field": "id", "equals": "x"}}, {"visible_when": {"field": "id", "in": ["a", "b"]}},
    ):
        object_schemas.normalize_declaration("widgets", _schema_with(field))


@pytest.mark.parametrize("permissions,expected", [
    # The engine reads a list only under edit, read or hidden and raised at
    # the first request that touched the field.
    ({"owner": ["role:a"]},
     "field 'note' permissions.owner: a list of principals belongs under edit, read or hidden, "
     "as {\"edit\": ['owner']}; give a principal one access level instead, as {'owner': \"read\"}"),
    ({"role:admin": ["role:a"]}, "permissions.role:admin: a list of principals belongs under edit, read or hidden"),
    ({"write": ["role:a"]}, "field 'note' permissions.write: 'write' is not DRON; write 'edit' for a list of principals"),
    ({"Hidden": ["public"]}, "permissions.Hidden: 'Hidden' is not DRON; write 'hidden' for a list of principals"),
    ({"default": ["edit"]}, "field 'note' permissions.default: access must be edit, read or hidden, not ['edit']"),
    ({"edit": [""]}, "permissions.edit: a principal must be non-empty text"),
])
def test_a_field_permission_list_under_a_key_the_engine_ignores_refuses_the_install(tmp_path, permissions, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with({"permissions": permissions}))
    assert "schemas/widgets.json" in message
    assert expected in message


def test_a_list_of_principals_under_edit_read_and_hidden_is_accepted():
    import object_schemas

    object_schemas.normalize_declaration("widgets", _schema_with({"permissions": {
        "edit": ["role:admin"], "read": ["registered"], "hidden": ["public"], "default": "read"}}))


@pytest.mark.parametrize("root,expected", [
    ({"name": ""}, "widgets: name '' is not a collection name"),
    ({"name": None}, "widgets: name None is not a collection name"),
    ({"unique": [{"fields": ["note"], "message": None}]}, "widgets: unique[0]: message must be text, not None"),
    ({"locked_when": [{"when": {"note": "x"}, "message": 5}]}, "widgets: locked_when[0]: message must be text, not 5"),
])
def test_a_blank_name_or_a_message_that_is_not_text_refuses_the_install(tmp_path, root, expected):
    message = _refused_install_and_dry_run(tmp_path, schema=_schema_with(**root))
    assert expected in message


@pytest.mark.parametrize("stored", [
    pytest.param(_schema_with({"validation": {"min": "abc"}}), id="a min that is not a number"),
    pytest.param(_schema_with({"permissions": {"default": "maybe", "owner": "readonly"}}),
                 id="a field permission level that is not one"),
    pytest.param(_schema_with({"relation": {"display_field": "name"}}), id="a relation with no collection"),
    pytest.param(_schema_with({"formula": "id + 1"}), id="a formula on a field that is not computed"),
    pytest.param(_schema_with({"rollup": GOOD_ROLLUP}), id="a rollup on a field that is not computed"),
    pytest.param(_schema_with(_rollup(op="median", field=None)), id="a rollup that could never compute"),
    pytest.param(_schema_with(hooks={"before_write": "bad name!"}), id="a hook name that is not an object id"),
    pytest.param(_schema_with(views={"list_mode": "grid"}), id="a list mode that is not one"),
    pytest.param(_schema_with({"validation": {"min_length": "3", "max_length": 2.5, "pattern": "("}}),
                 id="a length or pattern the engine would misread"),
    pytest.param(_schema_with({**_rollup_field(where=["status"], fk_field="1x"), "formula": "id + 1"}),
                 id="a field with a formula and a rollup with names that are not names"),
    pytest.param(_schema_with(hooks="hook_widgets", capabilities=["comments"], ui="compact",
                              views={"list_fields": "note", "related": "gadgets"}),
                 id="a section of the wrong shape"),
    pytest.param(_schema_with({"permissions": {"owner": ["role:a"]}}), id="a list of principals under a principal"),
    pytest.param(_schema_with({"label": 5, "default": ["a"], "ui": "wide", "visible_when": {"equals": "x"}}),
                 id="a field value of the wrong kind"),
    pytest.param(_schema_with({"relation": {"collection": "gadgets", "display_field": "full name"}}),
                 id="a relation display field that is not a name"),
    pytest.param(_schema_with({"type": "integer", "validation": {"exclusive_min": "1_0"}}),
                 id="an exclusive bound written with an underscore"),
])
def test_a_stored_schema_keeps_loading_with_a_value_dron_refuses(tmp_path, stored):
    """A box must not stop reading its own data over a value: what is already
    stored and what an operator saves through the schema API stay as lenient as
    before. Only a package declaration is held to DRON."""
    import object_schemas

    saved = object_schemas.replace_schema("widgets", stored, base_dir=tmp_path)
    assert object_schemas.get_schema("widgets", base_dir=tmp_path) == saved
    assert object_schemas.normalize_schema("widgets", saved) == saved
    # Nothing the declaration said was dropped or corrected on the way in.
    for key, value in stored.items():
        if key != "fields":
            assert saved[key] == value, key
    for given, kept in zip(stored["fields"], saved["fields"]):
        for key, value in given.items():
            assert kept[key] == value, key
