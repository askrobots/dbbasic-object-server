"""object_server._package_version: installed metadata, then pyproject.toml, then 0.0.1."""
from importlib import metadata

import object_server


def _no_metadata(name):
    raise metadata.PackageNotFoundError(name)


def test_installed_metadata_wins(monkeypatch):
    monkeypatch.setattr(object_server.importlib_metadata, "version", lambda name: "9.8.7")
    monkeypatch.setattr(object_server, "_pyproject_version", lambda path=None: "1.2.3")
    assert object_server._package_version() == "9.8.7"


def test_pyproject_beside_the_module_when_metadata_is_missing(monkeypatch):
    monkeypatch.setattr(object_server.importlib_metadata, "version", _no_metadata)
    expected = None
    for line in (object_server.Path(object_server.__file__).parent / "pyproject.toml").read_text().splitlines():
        if line.startswith("version"):
            expected = line.split('"')[1]
            break
    assert expected
    assert object_server._package_version() == expected


def test_default_when_neither_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(object_server.importlib_metadata, "version", _no_metadata)
    monkeypatch.setattr(object_server, "_pyproject_version", lambda path=None: None)
    assert object_server._package_version() == "0.0.1"
    assert object_server._pyproject_version(tmp_path / "missing.toml") is None


def test_pyproject_parse_reads_only_the_project_table(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[build-system]\nversion = "1"\n[project]\nname = "x"\nversion = "4.5.6"  # note\n[tool.x]\nversion = "7"\n')
    assert object_server._pyproject_version(path) == "4.5.6"
    path.write_text('[project]\nname = "x"\ndynamic = ["version"]\n[tool.x]\nversion = "7"\n')
    assert object_server._pyproject_version(path) is None
    path.write_text("[project]\nversion = 3\n")
    assert object_server._pyproject_version(path) is None


def test_pyproject_parse_refuses_what_is_not_a_string_version(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text("[project]\nversion = ''\n")
    assert object_server._pyproject_version(path) is None
    path.write_text("[project]\nversion = '1.0.0'\n")
    assert object_server._pyproject_version(path) == "1.0.0"
    path.write_text("not = [valid toml\n")
    assert object_server._pyproject_version(path) is None
    path.write_text("version = '2.0'\n")
    assert object_server._pyproject_version(path) is None
