"""scripts/try_package.py: install a package into a scratch directory, make users
with roles, and call the app as them with permission enforcement on.

It exists so a newcomer can check a schema or a rules change by running one
command instead of assembling an install, an identity registry, API keys and an
ASGI driver by hand (docs/package-authoring.md, "Try Your Change"). The claims
that matter, each tested here:

  - enforcement really is on (an anonymous caller and a caller outside the rule
    are refused, an owner and a role with a broader grant are served);
  - dependencies install first, and a dependency that is not beside the package
    is left out rather than failing the install;
  - nothing leaks out: the process environment is put back, the scratch
    directory is gone, and the repository's own data directory is untouched;
  - the command line prints status and body for each call and reports a bad call
    as a usage error, not a traceback.
"""

import json
import os

import pytest

from scripts import try_package
from scripts.try_package import Sandbox, SandboxError, package_order

SCHEMA = {
    "name": "widgets",
    "version": 1,
    "fields": [
        {"name": "id"},
        {"name": "title", "type": "text", "required": True},
        {"name": "owner_id", "type": "text"},
    ],
}
RULES = {
    "rules": [
        {"effect": "allow", "principal": "registered",
         "actions": ["create", "read", "update", "delete"],
         "collection": "widgets", "row_filter": {"owner_id": "$user_id"},
         "reason": "own rows"},
        {"effect": "allow", "principal": "role:auditor", "actions": ["read"],
         "collection": "widgets", "reason": "auditors read all"},
    ]
}


def write_package(root, package_id, dependencies=(), schema=SCHEMA, rules=RULES):
    folder = root / package_id
    (folder / "schemas").mkdir(parents=True)
    (folder / "permissions").mkdir()
    (folder / "dbbasic-package.json").write_text(json.dumps({
        "id": package_id, "name": package_id, "version": "0.1.0",
        "compatibility": {"dbbasic_object_server": ">=0.1.0"},
        "dependencies": list(dependencies), "objects": [],
        "schemas": [{"collection": "widgets", "path": "schemas/widgets.json"}] if schema else [],
        "permissions": [{"path": "permissions/rules.json"}] if rules else [],
        "seed": [], "migrations": [],
    }))
    if schema:
        (folder / "schemas" / "widgets.json").write_text(json.dumps(schema))
    if rules:
        (folder / "permissions" / "rules.json").write_text(json.dumps(rules))
    return folder


@pytest.fixture
def packages(tmp_path):
    root = tmp_path / "packages"
    write_package(root, "widgets")
    return root


def test_enforcement_is_on_and_roles_decide(packages):
    with Sandbox(["widgets"], packages_dir=packages) as box:
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("carol", roles=["auditor"])

        status, body = box.call("ann", "POST", "/collections/widgets/records",
                                {"title": "one", "owner_id": "ann"})
        assert status == 201
        record_id = body["record"]["id"]

        # The trap the docs name: a create that omits owner_id is refused, because
        # the record does not match the caller's own grant.
        status, body = box.call("ann", "POST", "/collections/widgets/records", {"title": "x"})
        assert (status, body["code"], body["error"]) == (403, "forbidden", "no matching role rule")

        listing = {who: box.call(who, "GET", "/collections/widgets/records")
                   for who in ("ann", "bob", "carol", "admin", "anon")}
        assert listing["ann"][1]["total"] == 1
        assert listing["bob"][1]["total"] == 0
        assert listing["carol"][1]["total"] == 1       # a grant with no row_filter reads every row
        assert listing["admin"][1]["total"] == 1
        assert listing["anon"][0] == 403

        assert box.call("carol", "PUT", f"/collections/widgets/records/{record_id}", {"title": "no"})[0] == 403
        assert box.call("ann", "PUT", f"/collections/widgets/records/{record_id}", {"title": "yes"})[0] == 200


def test_without_enforcement_only_the_admin_token_gets_in(packages):
    with Sandbox(["widgets"], packages_dir=packages, enforce=False) as box:
        box.add_user("ann")
        assert box.call("ann", "GET", "/collections/widgets/records")[0] in (401, 403)
        assert box.call("admin", "GET", "/collections/widgets/records")[0] == 200


def test_an_unknown_user_is_a_setup_error_not_a_silent_anonymous_call(packages):
    with Sandbox(["widgets"], packages_dir=packages) as box:
        with pytest.raises(SandboxError, match="unknown user 'dave'"):
            box.call("dave", "GET", "/collections/widgets/records")


def test_dependencies_install_first_and_missing_ones_are_left_out(tmp_path):
    root = tmp_path / "packages"
    write_package(root, "base", schema=None, rules=None)
    write_package(root, "middle", dependencies=["base"], schema=None, rules=None)
    write_package(root, "top", dependencies=["middle", {"id": "not-here", "version": ">=1"}],
                  schema=None, rules=None)
    assert package_order(["top"], root) == ["base", "middle", "top"]
    assert package_order(["top", "base"], root) == ["base", "middle", "top"]
    with pytest.raises(SandboxError, match="no package 'nope'"):
        package_order(["nope"], root)


def test_the_environment_and_the_scratch_directory_do_not_outlive_the_sandbox(packages):
    names = [try_package.object_server.DATA_DIR_ENV, try_package.object_server.ADMIN_TOKEN_ENV,
             try_package.object_server.PERMISSION_ENFORCEMENT_ENV, "DBBASIC_OBJECTS_DIR"]
    before = {name: os.environ.get(name) for name in names}
    with Sandbox(["widgets"], packages_dir=packages) as box:
        data_dir = box.data_dir
        assert os.environ[names[0]] == str(data_dir)
        assert data_dir.is_dir()
    assert {name: os.environ.get(name) for name in names} == before
    assert not data_dir.exists()


def test_a_kept_data_dir_survives(packages, tmp_path):
    keep = tmp_path / "keep"
    with Sandbox(["widgets"], packages_dir=packages, data_dir=keep) as box:
        box.add_user("ann")
    assert (keep / "schemas" / "widgets.json").is_file()
    assert (keep / "identity" / "users.tsv").is_file()


def test_a_failed_install_cleans_up_after_itself(tmp_path):
    root = tmp_path / "packages"
    write_package(root, "widgets", schema={"name": "widgets", "fields": "not a list"})
    before = os.environ.get(try_package.object_server.DATA_DIR_ENV)
    with pytest.raises(Exception):
        with Sandbox(["widgets"], packages_dir=root):
            pass
    assert os.environ.get(try_package.object_server.DATA_DIR_ENV) == before


def test_the_command_line_prints_each_call_and_chains_last_id(packages, capsys):
    code = try_package.main([
        "widgets", "--packages-dir", str(packages),
        "--user", "ann", "--user", "carol:auditor",
        "--call", 'ann POST /collections/widgets/records {"title": "one", "owner_id": "ann"}',
        "--call", 'ann PUT /collections/widgets/records/$last_id {"title": "two"}',
        "--call", "carol GET /collections/widgets/records?limit=1",
        "--call", "anon GET /collections/widgets/records",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "user carol: roles ['auditor']" in out
    assert out.count("-> 201") == 1
    assert out.count("-> 200") == 2           # the PUT and carol's list
    assert out.count("-> 403") == 1           # anonymous
    assert '"title": "two"' in out            # the update reached the record the create made


@pytest.mark.parametrize("argv, message", [
    (["nope"], "no package 'nope'"),
    (["widgets", "--call", "ann GET"], "a call is 'USER METHOD PATH"),
    (["widgets", "--call", "dave GET /collections/widgets/records"], "unknown user 'dave'"),
    (["widgets", "--user", "ann", "--call", "ann POST /collections/widgets/records {not json"], "not JSON"),
])
def test_a_bad_call_is_a_usage_error_not_a_traceback(packages, capsys, argv, message):
    code = try_package.main(argv[:1] + ["--packages-dir", str(packages)] + argv[1:])
    assert code == 2
    assert message in capsys.readouterr().err
