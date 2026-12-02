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
