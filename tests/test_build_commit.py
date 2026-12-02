import json

import pytest

import object_server
from test_object_server import auth_headers, enable_admin_token, request


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv(object_server.BUILD_COMMIT_ENV, raising=False)
    monkeypatch.setattr(object_server, "BUILD_COMMIT_FILE", tmp_path / "BUILD_COMMIT")
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(tmp_path / "data"))


def write_file(value):
    object_server.BUILD_COMMIT_FILE.write_text(value)


def test_unknown_when_nothing_set():
    assert object_server._build_commit() is None


def test_file_used_when_no_env():
    write_file("abc1234\n")
    assert object_server._build_commit() == "abc1234"


def test_env_wins_over_file(monkeypatch):
    write_file("abc1234")
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "DEADBEEF01")
    assert object_server._build_commit() == "deadbeef01"


def test_empty_file_is_unknown():
    write_file("\n")
    assert object_server._build_commit() is None


@pytest.mark.parametrize("bad", [
    "abc123", "g" * 8, "a" * 41, "abc1234\nx", "abc1234 <b>", "$(id)abcdef", "abc123 4",
])
def test_bad_values_are_null(monkeypatch, bad):
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, bad)
    assert object_server._build_commit() is None
    monkeypatch.delenv(object_server.BUILD_COMMIT_ENV)
    write_file(bad)
    assert object_server._build_commit() is None


def test_bad_env_does_not_fall_back_to_file(monkeypatch):
    write_file("abc1234")
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "nonsense!")
    assert object_server._build_commit() is None


def test_admin_status_reports_build_commit(monkeypatch):
    enable_admin_token(monkeypatch)
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "abc1234")
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert status == 200
    assert payload["build_commit"] == "abc1234"
    assert "version" in payload


def test_admin_status_null_when_unknown(monkeypatch):
    enable_admin_token(monkeypatch)
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert status == 200
    assert payload["build_commit"] is None


def test_health_does_not_expose_it(monkeypatch):
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "abc1234")
    enable_admin_token(monkeypatch)
    for query, headers in (("", None), ("metrics=true", auth_headers())):
        status, _, payload = request("/health", query_string=query, headers=headers)
        assert status == 200
        assert "build_commit" not in payload
        assert "abc1234" not in json.dumps(payload)


def test_startup_line(monkeypatch, capsys):
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "abc1234")
    object_server._note_build_once()
    assert "(build abc1234)" in capsys.readouterr().err
    monkeypatch.setenv(object_server.BUILD_COMMIT_ENV, "bad")
    object_server._note_build_once()
    assert "(build unknown)" in capsys.readouterr().err
