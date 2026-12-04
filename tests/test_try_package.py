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

        # A create naming someone else is refused: the record does not match the
        # caller's own grant. (One that omits owner_id is the caller's: the
        # server stamps it before the rule is asked; tests/test_create_owner_id.py.)
        status, body = box.call("ann", "POST", "/collections/widgets/records",
                                {"title": "x", "owner_id": "bob"})
        assert (status, body["code"], body["error"]) == (403, "forbidden", "no matching role rule for create on collection widgets")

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


def test_brief_prints_one_line_per_call_with_the_error_and_its_code(packages, capsys):
    code = try_package.main([
        "widgets", "--packages-dir", str(packages), "--brief", "--user", "ann",
        "--call", 'ann POST /collections/widgets/records {"owner_id": "ann"}',
        "--call", "anon GET /collections/widgets/records",
    ])
    lines = [line for line in capsys.readouterr().out.splitlines()
             if line.startswith(("ann ", "anon "))]
    assert code == 0
    assert lines[0] == "ann POST /collections/widgets/records -> 400  Record field 'title' is required"
    assert lines[1].startswith("anon GET /collections/widgets/records -> 403  forbidden ")


def test_the_default_row_title_order_is_the_one_the_browser_uses():
    """`--rows` is a Python mirror of the list renderer's `cardTitle`. If the
    JavaScript's default order changes and the mirror does not, `--rows`
    tells a developer their rows are labelled one way while the page labels
    them another, which is worse than not having `--rows`."""
    import re
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1]
              / "packages" / "app-theme" / "objects" / "site" / "list.py").read_text()
    chain = re.search(r"const auto = (r\.\w+(?:\s*\|\|\s*r\.\w+)+);", source).group(1)
    assert tuple(re.findall(r"r\.(\w+)", chain)) == try_package.AUTO_TITLE_FIELDS


def test_row_labels_follow_the_blocks_title_and_subtitle_fields():
    record = {"id": "n1", "content": "hello", "owner_id": "ann", "title": ""}
    assert try_package.row_title({}, record) == "hello"          # '' is skipped, as in JS ||
    assert try_package.row_title({"title_field": "owner_id"}, record) == "ann"
    assert try_package.row_title({"title_field": "missing"}, record) == "(none)"
    assert try_package.row_title({}, {}) == "(untitled)"
    assert try_package.row_subtitle({}, record) == ""
    assert try_package.row_subtitle({"subtitle_field": "owner_id"}, record) == "ann"
    assert try_package.row_subtitle(
        {"subtitle_field": "owner_id", "subtitle_label": "By"}, record) == "By: ann"


def test_rows_shows_what_each_person_would_see_in_a_seeded_list(capsys):
    code = try_package.main([
        "app-views", "app-notes", "--user", "ann", "--user", "bob", "--brief",
        "--call", 'ann POST /collections/notes/records {"content": "first note", "owner_id": "ann"}',
        "--rows", "ann /notes", "--rows", "bob /notes", "--rows", "ann /nowhere",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "list notes as ann: 1 row(s)" in out and "    first note" in out
    assert "list notes as bob: 0 row(s)" in out
    assert "no view has the route /nowhere" in out


def test_a_blank_subtitle_draws_no_line_and_a_boolean_reads_yes_or_no():
    block = {"subtitle_field": "pinned", "subtitle_label": "Pinned"}
    assert try_package.row_subtitle(block, {"pinned": ""}) == ""
    assert try_package.row_subtitle(block, {"pinned": "  "}) == ""
    assert try_package.row_subtitle(block, {}) == ""
    assert try_package.row_subtitle(block, {"pinned": "true"}) == "Pinned: true"   # no schema: as stored
    types = {"pinned": "boolean"}
    assert try_package.row_subtitle(block, {"pinned": "true"}, types) == "Pinned: Yes"
    assert try_package.row_subtitle(block, {"pinned": "false"}, types) == "Pinned: No"
    assert try_package.row_subtitle(block, {"pinned": ""}, types) == ""


def test_the_browser_subtitle_does_what_the_mirror_does():
    """No JS engine here, so pin the pieces of the real code the mirror copies:
    view_render skips a blank value and formats a boolean from cfg.fieldTypes,
    and the list generator is what fills cfg.fieldTypes from the schema."""
    from pathlib import Path
    packages = Path(__file__).resolve().parents[1] / "packages"
    render = (packages / "app-views" / "objects" / "site" / "view_render.py").read_text()
    assert 'if (v == null || String(v).trim() === "") return "";' in render
    assert 'cfg.fieldTypes[sf] === "boolean"' in render
    assert '(String(v) === "true" ? "Yes" : "No")' in render
    listing = (packages / "app-theme" / "objects" / "site" / "list.py").read_text()
    assert "cfg.fieldTypes[f.name] = String(f.type" in listing
