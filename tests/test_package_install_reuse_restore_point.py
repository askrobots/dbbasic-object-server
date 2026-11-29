"""Package install may name an existing backup instead of writing a new one."""

import json

import pytest

from test_object_server import (
    auth_headers,
    enable_admin_token,
    request,
    write_package,
    write_source,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    packages_root = tmp_path / "packages"
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    write_source(object_root / "site" / "home.py", "def GET(request): return {'before': True}\n")
    write_package(
        packages_root,
        "hello-world",
        {
            "id": "hello-world",
            "name": "Hello World",
            "version": "0.1.0",
            "objects": [{"id": "hello_world", "path": "objects/hello/world.py"}],
        },
        files=(("objects/hello/world.py", "def GET(request): return {'new': True}\n"),),
    )
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(packages_root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(object_root))
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_INSTALLS", "true")
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_RESTORE", "true")
    monkeypatch.delenv("DBBASIC_BACKUPS_DIR", raising=False)
    enable_admin_token(monkeypatch)
    return data_dir, object_root


def _install(body):
    return request(
        "/packages/hello-world/install",
        method="POST",
        body=json.dumps(body).encode(),
        headers=auth_headers(),
    )


def _backup_names(data_dir):
    directory = data_dir / "backups"
    return sorted(p.name for p in directory.glob("*.tar.gz")) if directory.is_dir() else []


def _make_backup():
    status, _, payload = request("/admin/backups", method="POST", headers=auth_headers())
    assert status == 201
    return payload["backup"]["id"]


def _no_changes():
    _, _, history = request("/packages/hello-world/changes", headers=auth_headers())
    return history["changes"] == []


def test_install_reuses_named_backup_and_restore_uses_it(env):
    data_dir, object_root = env
    backup_id = _make_backup()
    assert _backup_names(data_dir) == [backup_id]

    status, _, result = _install({"allow_replace": True, "restore_point": backup_id})

    assert status == 201
    assert _backup_names(data_dir) == [backup_id]  # nothing new written
    restore_point = result["restore_point"]
    assert restore_point["path"] == str(data_dir / "backups" / backup_id)
    assert set(restore_point) == {
        "path", "format_version", "created_at", "files", "bytes", "warnings",
    }
    assert (object_root / "hello" / "world.py").is_file()

    change = result["changes"]["installed"]
    assert change["details"]["restore_point"] == restore_point

    status, _, restored = request(
        "/packages/hello-world/restore",
        method="POST",
        body=json.dumps(
            {"change_id": change["change_id"], "confirm": "restore-runtime"}
        ).encode(),
        headers=auth_headers(),
    )
    assert status == 200
    assert restored["restore_point"]["path"] == restore_point["path"]
    assert not (object_root / "hello" / "world.py").exists()
    assert (object_root / "site" / "home.py").is_file()


def test_install_without_field_still_writes_its_own_restore_point(env):
    data_dir, _ = env
    status, _, result = _install({})
    assert status == 201
    names = _backup_names(data_dir)
    assert len(names) == 1 and names[0].endswith("-package-hello-world.tar.gz")
    assert result["restore_point"]["path"].endswith(names[0])


def test_missing_backup_is_refused_before_anything_is_written(env):
    data_dir, object_root = env
    status, _, payload = _install({"restore_point": "20990101T000000Z-manual.tar.gz"})
    assert status == 409
    assert payload["status"] == "error"
    assert not (object_root / "hello" / "world.py").exists()
    assert _backup_names(data_dir) == []
    assert _no_changes()


def test_unreadable_archive_is_refused(env):
    data_dir, object_root = env
    (data_dir / "backups").mkdir(parents=True)
    (data_dir / "backups" / "junk.tar.gz").write_bytes(b"not a tarball")
    status, _, _ = _install({"restore_point": "junk.tar.gz"})
    assert status == 409
    assert not (object_root / "hello" / "world.py").exists()
    assert _no_changes()


@pytest.mark.parametrize(
    "value",
    [
        "../x.tar.gz",
        "a/b.tar.gz",
        "..\\x.tar.gz",
        "/etc/passwd",
        "not-an-archive.txt",
        "",
        "  ",
        7,
        True,
        ["a.tar.gz"],
        None,
    ],
)
def test_malformed_restore_point_is_a_400_and_writes_nothing(env, value):
    data_dir, object_root = env
    status, _, payload = _install({"restore_point": value})
    assert status == 400
    assert payload["status"] == "error"
    assert not (object_root / "hello" / "world.py").exists()
    assert _backup_names(data_dir) == []
    assert _no_changes()


def test_install_with_restore_point_still_requires_admin(env):
    status, _, _ = request(
        "/packages/hello-world/install",
        method="POST",
        body=json.dumps({"restore_point": "x.tar.gz"}).encode(),
    )
    assert status in (401, 403)
