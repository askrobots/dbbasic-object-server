"""scripts/new_package.py writes a package that works as written.

The claim the docs make ("Start From A Scaffold") is that the scaffold installs,
enforces its owner rule, lists its rows on its page, and is valid DRON. Each is
checked here on a package written into a scratch directory.
"""

import json
import shutil
from pathlib import Path

import pytest

from scripts import new_package
from scripts.try_package import Sandbox, view_rows
from test_dron_schema import (
    COLLECTION_SCHEMA, PACKAGE_SCHEMA, PERMISSIONS_SCHEMA, ROUTE_COLUMNS,
    _tsv_rows, _view_row_problems, schema_errors,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root(tmp_path):
    packages = tmp_path / "packages"
    for name in ("app-nav", "app-views"):
        shutil.copytree(ROOT / "packages" / name, packages / name)
    return packages


def test_the_scaffold_is_valid_dron(root):
    package = new_package.create_package("app-tickets", packages_dir=root)
    read = lambda relative: json.loads((package / relative).read_text())  # noqa: E731
    assert not schema_errors(read("dbbasic-package.json"), PACKAGE_SCHEMA)
    assert not schema_errors(read("schemas/tickets.json"), COLLECTION_SCHEMA)
    assert not schema_errors(read("permissions/rules.json"), PERMISSIONS_SCHEMA)
    for row in _tsv_rows(package / "seed" / "views.tsv"):
        assert not _view_row_problems(row)
    for row in _tsv_rows(package / "seed" / "site_routes.tsv"):
        assert set(row) <= ROUTE_COLUMNS


def test_the_scaffold_installs_and_each_person_sees_only_their_own_rows(root, monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    new_package.create_package("app-tickets", packages_dir=root)
    with Sandbox(["app-tickets"], packages_dir=root) as box:
        assert box.installed == ["app-nav", "app-views", "app-tickets"]
        box.add_user("ann")
        box.add_user("bob")
        path = "/collections/tickets/records"
        assert box.call("ann", "POST", path, {"title": "first", "notes": "n", "owner_id": "ann"})[0] == 201
        assert box.call("ann", "POST", path, {"notes": "no title", "owner_id": "ann"})[0] == 400
        assert box.call("ann", "POST", path, {"title": "x", "owner_id": "bob"})[0] == 403
        assert box.call("ann", "GET", path)[1]["total"] == 1
        assert box.call("bob", "GET", path)[1]["total"] == 0
        assert box.call("anon", "GET", path)[0] in (401, 403)
        assert box.call("ann", "GET", "/tickets")[0] == 200
        lines = view_rows(box, "ann", "/tickets")
        assert any("first  /  n" in line for line in lines), lines
        entries = box.call("ann", "GET", "/objects/action_nav_entries")[1]["entries"]
        assert "tickets" in {entry["id"] for entry in entries}


def test_the_scaffold_names_the_dron_version_this_server_reads(root):
    import object_packages

    package = new_package.create_package("app-tickets", packages_dir=root)
    manifest = json.loads((package / "dbbasic-package.json").read_text())
    assert manifest["dron"] == object_packages.DRON_VERSION


def test_an_id_with_dashes_and_no_app_prefix_names_the_collection(root):
    package = new_package.create_package("support-cases", packages_dir=root)
    assert (package / "schemas" / "support_cases.json").is_file()
    assert new_package.collection_for("app-time-logs") == "time_logs"


def test_it_will_not_overwrite_or_accept_a_bad_id(root, capsys):
    new_package.create_package("app-tickets", packages_dir=root)
    with pytest.raises(new_package.ScaffoldError, match="already exists"):
        new_package.create_package("app-tickets", packages_dir=root)
    assert new_package.main(["Bad Id", "--dir", str(root)]) == 2
    assert new_package.main(["app-tickets", "--dir", str(root)]) == 2
    assert "error:" in capsys.readouterr().err
    assert new_package.main(["app-things", "--dir", str(root)]) == 0
    assert "try_package.py app-things" in capsys.readouterr().out
