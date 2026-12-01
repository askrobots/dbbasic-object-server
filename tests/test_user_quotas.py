"""Per-user quotas: objects, state bytes, file bytes.

The sandbox simulation stored 30 MiB of state and created 60 objects as one
customer without a single refusal. Each limit is tested at the limit (allowed)
and one past it (refused with a message naming the env var), and through the
paths a customer actually uses: POST /objects, the state helper and the
``_files`` helper (through the sandbox proxy, under unsafe-dev), plus the
direct managers.
"""
from __future__ import annotations

import json

import pytest

import object_files
import object_sandbox
import object_server
import object_state
import object_user_quotas as quotas
from runtime_modes import configure, run_object, write_object
from test_object_server import (
    create_identity_session,
    enable_admin_token,
    request,
    session_headers,
)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    object_sandbox.shutdown()


@pytest.fixture
def box(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    enable_admin_token(monkeypatch)
    monkeypatch.setenv(object_server.USER_SOURCE_WRITES_ENV, "true")
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    token, _ = create_identity_session({"user_id": "5"})
    return data_dir, root, session_headers(token)


def _create(headers, name):
    return request(
        "/objects",
        method="POST",
        body=json.dumps({"name": name, "code": "def GET(request):\n    return {}\n"}).encode(),
        headers=headers,
    )


# -- object count ----------------------------------------------------------------


def test_object_count_allows_up_to_the_limit_then_refuses(box, monkeypatch):
    _data_dir, _root, headers = box
    monkeypatch.setenv(quotas.MAX_OBJECTS_ENV, "3")
    for i in range(3):
        status, _, payload = _create(headers, f"o{i}")
        assert status == 201, payload
    status, _, payload = _create(headers, "o3")
    assert status == 403
    assert quotas.MAX_OBJECTS_ENV in payload["error"] and "limit is 3" in payload["error"]


def test_object_count_is_per_user_and_zero_means_unlimited(box, monkeypatch):
    _data_dir, _root, headers = box
    monkeypatch.setenv(quotas.MAX_OBJECTS_ENV, "1")
    assert _create(headers, "a")[0] == 201
    assert _create(headers, "b")[0] == 403
    other, _ = create_identity_session({"user_id": "6"})
    assert _create(session_headers(other), "a")[0] == 201
    monkeypatch.setenv(quotas.MAX_OBJECTS_ENV, "0")
    assert _create(headers, "b")[0] == 201


# -- state bytes -----------------------------------------------------------------


def test_state_manager_refuses_a_user_object_past_the_limit(tmp_path, monkeypatch):
    monkeypatch.setenv(quotas.MAX_STATE_BYTES_ENV, "2000")
    mgr = object_state.ObjectStateManager("u_5_x", tmp_path)
    mgr.set("k", "a" * 500)
    with pytest.raises(quotas.UserQuotaExceededError) as err:
        mgr.set("big", "b" * 2000)
    assert quotas.MAX_STATE_BYTES_ENV in str(err.value)
    assert object_state.get_object_state("u_5_x", tmp_path) == {"k": "a" * 500}


def test_state_file_exactly_at_the_limit_is_allowed_one_byte_over_is_not(tmp_path, monkeypatch):
    # fixed timestamp: the row is "k\t<value>\t1.0\n", so the size is exact
    state_file = object_state.object_state_file("u_5_x", tmp_path)
    exact = len("k\t\t1.0\n") + 1000
    monkeypatch.setenv(quotas.MAX_STATE_BYTES_ENV, str(exact))
    object_state._write_object_state(state_file, {"k": "a" * 1000}, timestamp=1.0)
    assert state_file.stat().st_size == exact
    state_file.unlink()
    with pytest.raises(quotas.UserQuotaExceededError):
        object_state._write_object_state(state_file, {"k": "a" * 1001}, timestamp=1.0)
    assert not state_file.exists()


def test_state_limit_never_applies_to_system_objects(tmp_path, monkeypatch):
    monkeypatch.setenv(quotas.MAX_STATE_BYTES_ENV, "100")
    object_state.ObjectStateManager("tools_big", tmp_path).set("k", "a" * 10_000)


def test_over_limit_user_can_still_delete_keys_to_recover(tmp_path, monkeypatch):
    mgr = object_state.ObjectStateManager("u_5_x", tmp_path)
    mgr.set("a", "x" * 1500)
    mgr.set("b", "y" * 1500)
    monkeypatch.setenv(quotas.MAX_STATE_BYTES_ENV, "1000")
    mgr.delete("a")  # still over, but smaller: allowed


STATE_WRITER = """
def POST(request):
    _state_manager.set("blob", "z" * int(request["size"]))
    return {"stored": True}
"""


def test_state_quota_applies_through_the_sandbox_proxy(box, monkeypatch):
    _data_dir, root, _headers = box
    monkeypatch.setenv(quotas.MAX_STATE_BYTES_ENV, "4000")
    write_object(root, "u_5_w", STATE_WRITER)
    ok = run_object("in_process", root, "u_5_w", "POST", {"size": 1000})
    assert ok.ok, ok.error
    over = run_object("in_process", root, "u_5_w", "POST", {"size": 5000})
    assert not over.ok
    assert quotas.MAX_STATE_BYTES_ENV in str(over.error)


# -- file bytes ------------------------------------------------------------------


def test_files_quota_counts_all_of_a_users_objects(tmp_path, monkeypatch):
    monkeypatch.setenv(quotas.MAX_FILES_BYTES_ENV, "1000")
    object_files.write_object_file("u_5_a", "one.bin", b"x" * 600, tmp_path)
    object_files.write_object_file("u_5_b", "two.bin", b"x" * 400, tmp_path)  # exactly 1000
    with pytest.raises(object_files.ObjectFileTooLargeError) as err:
        object_files.write_object_file("u_5_a", "three.bin", b"x", tmp_path)
    assert quotas.MAX_FILES_BYTES_ENV in str(err.value)
    # replacing a file counts the difference, not the sum
    object_files.write_object_file("u_5_a", "one.bin", b"y" * 600, tmp_path, overwrite=True)
    # another user and system objects are unaffected
    object_files.write_object_file("u_6_a", "one.bin", b"x" * 1000, tmp_path)
    object_files.write_object_file("tools_t", "big.bin", b"x" * 5000, tmp_path)


FILE_WRITER = """
def POST(request):
    _files.put("f.bin", b"q" * int(request["size"]))
    return {"stored": True}
"""


def test_files_quota_applies_through_the_sandbox_proxy(box, monkeypatch):
    _data_dir, root, _headers = box
    monkeypatch.setenv(quotas.MAX_FILES_BYTES_ENV, "2000")
    write_object(root, "u_5_f", FILE_WRITER)
    assert run_object("in_process", root, "u_5_f", "POST", {"size": 2000}).ok
    over = run_object("in_process", root, "u_5_f", "POST", {"size": 2001})
    assert not over.ok
    assert quotas.MAX_FILES_BYTES_ENV in str(over.error)
