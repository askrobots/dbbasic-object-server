"""`object_sandbox.py --status` run by someone other than the service user.

The launcher answers only the server's uid, so root inside the container sees
"no launcher" on a host that is serving user objects. The status output then
says to run the check as the service user instead of REFUSED. Only the
operator's verdict line changes: `available` and the exit status do not.
"""
import os
import stat
from types import SimpleNamespace

import pytest

import object_sandbox

pytestmark = pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX only")

SOCKET = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=0, st_gid=990)
HINT = "run this as the service user (docker compose exec -u dbbasic ..."


def refused(**changes):
    status = {"available": False, "mode": "strict", "uid_separation": False,
              "launcher_socket": "/run/example/launcher.sock",
              "reason": "no sandbox launcher answers at /run/example/launcher.sock"}
    status.update(changes)
    return status


def test_root_beside_a_launcher_socket_of_the_service_group_is_the_wrong_caller():
    assert object_sandbox._not_the_service_user(refused(), 0, {0}, SOCKET) is True


def test_another_user_outside_the_service_group_is_the_wrong_caller():
    assert object_sandbox._not_the_service_user(refused(), 1001, {1001, 27}, SOCKET) is True
    # and one who may not even look into the socket's directory
    assert object_sandbox._not_the_service_user(refused(), 1001, {1001}, PermissionError(13, "denied")) is True


def test_the_service_user_keeps_the_real_refusal():
    assert object_sandbox._not_the_service_user(refused(), 990, {990}, SOCKET) is False


def test_no_launcher_socket_at_all_is_a_real_refusal_for_anyone():
    assert object_sandbox._not_the_service_user(refused(), 0, {0}, None) is False
    plain_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o660, st_uid=0, st_gid=990)
    assert object_sandbox._not_the_service_user(refused(), 0, {0}, plain_file) is False


def test_a_refusal_that_is_not_about_the_launcher_is_never_blamed_on_the_caller():
    # the launcher answered (so the caller IS the server's uid): Landlock too old, server is root, ...
    answered = refused(uid_separation=True, reason="user objects are not run while the server runs as root")
    assert object_sandbox._not_the_service_user(answered, 0, {0}, SOCKET) is False
    # a root-group socket means the configured server user is root: nothing to switch to
    root_socket = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=0, st_gid=0)
    assert object_sandbox._not_the_service_user(refused(), 0, {0}, root_socket) is False
    assert object_sandbox._not_the_service_user(refused(available=True), 0, {0}, SOCKET) is False
    assert object_sandbox._not_the_service_user(refused(mode=object_sandbox.UNSAFE_DEV), 0, {0}, SOCKET) is False


def _operator_status(monkeypatch, status, *, uid, socket_info):
    monkeypatch.setattr(object_sandbox, "isolation_status", lambda: dict(status))
    monkeypatch.setattr(object_sandbox.os, "getuid", lambda: uid)
    monkeypatch.setattr(object_sandbox.os, "getgid", lambda: uid)
    monkeypatch.setattr(object_sandbox.os, "getgroups", lambda: [uid])

    def fake_stat(path, *args, **kwargs):
        assert path == status["launcher_socket"]
        if isinstance(socket_info, Exception):
            raise socket_info
        return socket_info

    monkeypatch.setattr(object_sandbox.os, "stat", fake_stat)
    return object_sandbox._status_for_operator()


def test_status_as_root_says_to_run_as_the_service_user_and_still_fails(monkeypatch):
    status = _operator_status(monkeypatch, refused(), uid=0, socket_info=SOCKET)
    assert HINT in status["verdict"] and "uid 0" in status["verdict"]
    assert "REFUSED" not in status["verdict"]
    assert status["available"] is False        # --status exits 0 only when available


def test_status_as_the_service_user_still_says_refused(monkeypatch):
    status = _operator_status(monkeypatch, refused(), uid=990, socket_info=SOCKET)
    assert status["verdict"].startswith("user objects REFUSED: no sandbox launcher answers")
    assert status["available"] is False


def test_status_without_a_launcher_socket_still_says_refused_to_root(monkeypatch):
    status = _operator_status(monkeypatch, refused(), uid=0, socket_info=FileNotFoundError(2, "missing"))
    assert status["verdict"].startswith("user objects REFUSED")


def test_the_servers_own_verdict_line_is_unchanged():
    """The startup banner and the daemon use _verdict directly: a server that cannot reach its launcher
    still says REFUSED."""
    assert object_sandbox._verdict(refused()).startswith("user objects REFUSED: ")
