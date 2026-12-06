"""A package says which DRON it was written for, and a server refuses one it cannot read.

The manifest's optional `dron` key is "MAJOR.MINOR" (docs/dron.md,
"Versioning"). A server reads its own version and every earlier minor of the
same major; a later minor or another major may say something this server
would misread, so the install is refused before anything is written, with a
message naming both versions. A manifest without the key was written before
versions were declared and installs as it always did. Only a package
declaration is held to this: nothing stored on a box is refused for the
version it names.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import object_packages
from test_dron_loader_refusals import _refused_install, _snapshot, _write_package


def _install(tmp_path: Path, **manifest_extra):
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir(exist_ok=True)
    _write_package(packages, manifest_extra=manifest_extra)
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    return data


def test_the_server_reads_one_dron_version_and_says_which():
    major, minor = object_packages.DRON_VERSION.split(".")
    assert (major, minor) == ("0", "3")


def test_a_manifest_without_the_key_installs_as_before(tmp_path):
    data = _install(tmp_path)
    assert (data / "schemas" / "widgets.json").is_file()


@pytest.mark.parametrize("version", ["0.3", "0.2", "0.1", "0.0"])
def test_the_servers_version_or_an_earlier_minor_installs(tmp_path, version):
    data = _install(tmp_path, dron=version)
    assert (data / "schemas" / "widgets.json").is_file()


@pytest.mark.parametrize("value", [0.2, 2, True, None, "", "0", "0.2.0", "v0.2", " 0.2", "0.2 ", "0.02", "00.2",
                                   "0.x", "zero.two", ["0", "2"], {"major": 0}])
def test_a_value_that_is_not_major_dot_minor_text_is_refused_and_names_the_key(tmp_path, value):
    message = _refused_install(tmp_path, manifest_extra={"dron": value})
    assert "dbbasic-package.json" in message
    assert f"dron {value!r} is not a DRON version" in message
    assert '"MAJOR.MINOR"' in message and "this server reads DRON 0.3" in message


def test_a_later_minor_is_refused_naming_both_versions_and_the_upgrade(tmp_path):
    message = _refused_install(tmp_path, manifest_extra={"dron": "0.4"})
    assert "dbbasic-package.json" in message
    assert "written for DRON 0.4" in message and "this server reads DRON 0.3" in message
    assert "upgrade the server" in message


@pytest.mark.parametrize("version", ["1.0", "1.2", "7.0"])
def test_a_later_major_is_refused_naming_both_versions_and_the_upgrade(tmp_path, version):
    message = _refused_install(tmp_path, manifest_extra={"dron": version})
    assert f"written for DRON {version}" in message and "this server reads DRON 0.3" in message
    assert "upgrade the server" in message


def test_an_earlier_major_is_refused_and_says_the_package_needs_updating(tmp_path, monkeypatch):
    monkeypatch.setattr(object_packages, "DRON_VERSION", "1.0")
    message = _refused_install(tmp_path, manifest_extra={"dron": "0.2"})
    assert "written for DRON 0.2" in message and "this server reads DRON 1.0" in message
    assert "update the package" in message
    assert "upgrade the server" not in message


def test_the_version_is_judged_before_the_sections_a_later_dron_may_add(tmp_path):
    """A later DRON may add a section. The author is told about the version,
    which is the cause, not about the section."""
    message = _refused_install(tmp_path, manifest_extra={"dron": "0.4", "workflows": []})
    assert "written for DRON 0.4" in message
    assert "unknown section" not in message


def test_a_refused_upgrade_leaves_the_installed_version_exactly_as_it_was(tmp_path):
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    _install(tmp_path)
    before = _snapshot(data, objects)
    shutil.rmtree(packages / "widgets")
    _write_package(packages, manifest_extra={"dron": "0.4"})
    with pytest.raises(object_packages.InvalidPackageManifestError, match="written for DRON 0.4"):
        object_packages.install_package("widgets", root=packages, base_dir=data,
                                        object_roots=[objects], allow_replace=True)
    assert _snapshot(data, objects) == before


def test_a_dry_run_reports_the_refusal_and_its_reason(tmp_path):
    packages, data = tmp_path / "packages", tmp_path / "data"
    _write_package(packages, manifest_extra={"dron": "0.4"})
    with pytest.raises(object_packages.InvalidPackageManifestError,
                       match=r"written for DRON 0\.4.*this server reads DRON 0\.3"):
        object_packages.dry_run_package("widgets", root=packages, base_dir=data, object_roots=[tmp_path])
    assert not data.exists()

