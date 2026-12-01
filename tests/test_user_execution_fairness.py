"""One user's flood must not take the shared execution pool from everyone.

The sandbox simulation (2026-12-01) ran 40 slow requests as one user: 32 got
"Server is busy" and so did a different user's object. A per-user cap makes the
over-limit user the only one refused, with 429 and Retry-After.
"""
from __future__ import annotations

import pytest

import object_sandbox
import object_server
from runtime_modes import configure, write_object
from test_object_server import auth_headers, claim_limit_slot, create_identity_session, enable_admin_token, session_headers, request as _request


TOKENS = {}


def request(path, user=None):
    """As a signed-in customer (user id given), or as the operator."""
    if user is None:
        return _request(path, headers=auth_headers())
    return _request(path, headers=session_headers(TOKENS[user]))


@pytest.fixture
def two_users(tmp_path, monkeypatch):
    _data_dir, root = configure(monkeypatch, tmp_path)
    source = "def GET(request):\n    return {'ok': True}\n"
    write_object(root, "u_1_hello", source)
    write_object(root, "u_2_hello", source)
    write_object(root, "basics_ping", source)
    enable_admin_token(monkeypatch)
    for uid in (1, 2):
        TOKENS[uid], _ = create_identity_session({"user_id": str(uid)})
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    monkeypatch.setenv(object_server.MAX_CONCURRENT_EXECUTIONS_PER_USER_ENV, "2")
    yield
    object_sandbox.shutdown()


def _saturate(uid, n=2):
    return [
        claim_limit_slot_keyed(str(uid), n) for _ in range(n)
    ]


def claim_limit_slot_keyed(key, limit):
    token = object_server._user_execution_limiter.try_acquire(key, limit)
    assert token is not None
    return token


def test_over_limit_user_gets_429_with_retry_after(two_users):
    tokens = _saturate(1)
    try:
        status, headers, payload = request("/objects/u_1_hello", 1)
    finally:
        for t in tokens:
            t.release()
    assert status == 429
    assert headers[b"retry-after"] == b"1"
    assert payload["limit"] == "user_object_executions"


def test_other_user_and_system_objects_still_run_when_one_user_saturates(two_users):
    tokens = _saturate(1)
    try:
        assert request("/objects/u_2_hello", 2)[0] == 200
        assert request("/objects/basics_ping")[0] == 200
    finally:
        for t in tokens:
            t.release()


def test_slot_is_released_after_execution(two_users):
    for _ in range(5):
        assert request("/objects/u_1_hello", 1)[0] == 200
    assert object_server._user_execution_limiter.snapshot() == {}


def test_user_cap_does_not_hold_a_global_slot_when_refused(two_users, monkeypatch):
    monkeypatch.setenv(object_server.MAX_CONCURRENT_EXECUTIONS_ENV, "1")
    tokens = _saturate(1)
    try:
        assert request("/objects/u_1_hello", 1)[0] == 429
        # the pool's only slot is still free for another user
        assert request("/objects/u_2_hello", 2)[0] == 200
    finally:
        for t in tokens:
            t.release()


def test_global_busy_releases_the_user_slot(two_users, monkeypatch):
    monkeypatch.setenv(object_server.MAX_CONCURRENT_EXECUTIONS_ENV, "1")
    token = claim_limit_slot(object_server._execution_limiter, 1)
    try:
        assert request("/objects/u_1_hello", 1)[0] == 503
    finally:
        token.release()
    assert object_server._user_execution_limiter.snapshot() == {}


def test_per_user_cap_zero_disables(two_users, monkeypatch):
    monkeypatch.setenv(object_server.MAX_CONCURRENT_EXECUTIONS_PER_USER_ENV, "0")
    tokens = [object_server._user_execution_limiter.try_acquire("1", 0) for _ in range(5)]
    assert all(t is not None for t in tokens)
    assert request("/objects/u_1_hello", 1)[0] == 200


def test_admin_is_not_capped_per_user(two_users):
    tokens = _saturate(1)
    try:
        assert request("/objects/u_1_hello")[0] == 200  # the operator
    finally:
        for t in tokens:
            t.release()
