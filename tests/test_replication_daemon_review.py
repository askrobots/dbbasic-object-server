"""Review findings on the follower's daemon (replication phase 5), each
reproduced first:

  * HIGH: the daemon decided follower or primary from DBBASIC_FOLLOWER_OF
    alone. With it missing from the daemon's environment on a box whose
    state.json said follower, every reaction ran (the mail outbox resent
    each poll). Both disagreements now refuse to start, in the daemon and
    the server, and hold the daemon mid-run;
  * MED: a digest's seq is the primary's whole-journal head, so on a busy
    primary every stream was skipped and a hand-edited row never found;
  * request_reseed lost to a digest pass saving follower.json;
  * the attention item never appeared once app-nav was installed later;
  * primary text forged lines in the daemon's log;
  * lag_seconds said 0 while the follower could not reach its primary.
"""

from __future__ import annotations

import json
import os
import time

import pytest

import object_daemon
import object_replication as replication
import object_replication_journal as journal
import object_server
from test_replication_daemon import (  # noqa: F401 - the fixtures
    PRIMARY_ORDER,
    _attention_rows,
    _diverge,
    _flip_one_byte,
    _spy_on_every_pass,
    digest,
    with_attention,
)
from test_replication_follower import (  # noqa: F401 - the fixture
    boxes,
    follower_state,
    pull,
    transport_to,
    write_event,
    write_note,
)

# --- HIGH: the environment and state.json disagree ---------------------------------------------


def test_a_follower_box_without_the_variable_runs_no_reaction(boxes, monkeypatch):
    """The first poll (no state.json yet) is a primary's; once state.json
    says follower, a daemon whose environment lacks DBBASIC_FOLLOWER_OF
    runs the heartbeat and the rate-limit cleanup only: no reaction, no
    pull."""
    primary, follower = boxes
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        # Box.active() puts the variable back as it was on the way out
        # (monkeypatch would restore the follower's URL after the test).
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        loop = object_daemon.DaemonLoop()
        object_daemon.run_passes(follower.data, object(), loop)
        assert calls == PRIMARY_ORDER
    write_note(primary, "n1")
    pull(primary, follower)
    assert journal.read_state(follower.data)["role"] == "follower"
    calls.clear()
    with follower.active():
        # Box.active() puts the variable back as it was on the way out
        # (monkeypatch would restore the follower's URL after the test).
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        object_daemon.run_passes(follower.data, object(), loop)
        object_daemon.run_passes(follower.data, object(), loop)
    assert calls == ["_beat", "cleanup_ratelimit"] * 2
    assert "not set" in loop.held


def test_a_follower_box_without_the_variable_refuses_to_start(boxes, monkeypatch, capsys):
    primary, follower = boxes
    pull(primary, follower)
    with follower.active():
        # Box.active() puts the variable back as it was on the way out
        # (monkeypatch would restore the follower's URL after the test).
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        with pytest.raises(SystemExit) as stopped:
            object_daemon._follower_settings_or_exit(follower.data)
        refusal = object_server._check_replication_settings()
    assert stopped.value.code == 2
    assert "says this box is follower" in capsys.readouterr().err
    assert refusal and "says this box is follower" in refusal


def test_a_primary_with_entries_and_a_stale_variable_refuses_to_start(boxes, monkeypatch,
                                                                       capsys):
    """A promoted box whose environment still says follower: refused (not
    "Follower: reactions off"), in the daemon and the server."""
    primary, _follower = boxes
    write_note(primary, "n1")
    monkeypatch.setenv(replication.FOLLOWER_KEY_FILE_ENV, "/nonexistent/key")
    with primary.active():
        os.environ[replication.FOLLOWER_OF_ENV] = "https://other.example"
        with pytest.raises(SystemExit) as stopped:
            object_daemon._follower_settings_or_exit(primary.data)
        refusal = object_server._check_replication_settings()
    assert stopped.value.code == 2
    assert "says this box is primary" in capsys.readouterr().err
    assert refusal and "Unset DBBASIC_FOLLOWER_OF" in refusal
    assert journal.read_state(primary.data)["role"] == "primary"  # not demoted


def test_agreeing_roles_start(boxes):
    primary, follower = boxes
    with primary.active():
        assert object_daemon._follower_settings_or_exit(primary.data) is None
    with follower.active():
        assert object_daemon._follower_settings_or_exit(follower.data) is not None


# --- MED: a busy primary ----------------------------------------------------------------------


def test_a_hand_edit_is_found_while_the_primary_writes_elsewhere(boxes):
    """notes is edited by hand; the primary writes only events, between the
    pull and every digest. One pass finds it."""
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    write_event(primary, "e1")
    pull(primary, follower)
    _flip_one_byte(follower, "notes", b"hello", b"hellp")
    write_event(primary, "busy")  # the head moves on another stream
    result = digest(primary, follower)
    assert result["diverged"] and result["diverged"]["stream"] == "notes"
    assert follower_state(follower)["state"] == "diverged"


def test_a_pass_that_compares_nothing_is_retried_at_the_next_idle_pass(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    loop = object_daemon.DaemonLoop()
    monkeypatch.setattr(replication, "digest_once",
                        lambda *a, **k: {"compared": [], "skipped": {"notes": "x"},
                                         "diverged": None, "error": None, "busy": False})
    with follower.active():
        object_daemon.process_follower_digest(base_dir=follower.data, loop=loop, pulled=[],
                                              now=time.time())
    assert loop.digest_after_catch_up


# --- LOW --------------------------------------------------------------------------------------


def test_request_reseed_is_not_lost_to_a_digest_pass(boxes):
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    pull(primary, follower)
    real = transport_to(primary, follower.key)
    refused = []

    def racing(route, query, max_bytes):
        answer = real(route, query, max_bytes)
        with follower.active():
            try:
                replication.request_reseed(follower.data)
            except replication.FollowerBusyError:
                refused.append(route)
        return answer

    digest(primary, follower, transport=racing)
    assert refused == ["digest"]  # told to try again, not silently dropped
    with follower.active():
        replication.request_reseed(follower.data)
    assert follower_state(follower)["state"] == "reseeding"


def test_the_attention_item_appears_once_attention_counts_is_installed(boxes):
    primary, follower = boxes
    replication._ATTENTION_SYNCED.clear()
    _diverge(primary, follower)
    with follower.active():
        assert replication.sync_attention(follower.data) is None  # nowhere to write it
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "packages" / "app-nav" / "schemas"
    (follower.data / "schemas" / "attention_counts.json").write_text(
        (source / "attention_counts.json").read_text())
    with follower.active():
        assert replication.sync_attention(follower.data) == "raised"
    assert [r for r in _attention_rows(follower) if r["id"] == replication.ATTENTION_ITEM_ID]
    replication._ATTENTION_SYNCED.clear()


@pytest.mark.parametrize("status, payload", [
    (403, {"status": "error", "code": "nope\n[2026-12-05 10:00:00] [ERROR] forged"}),
    (409, {"status": "error", "code": "not_primary",
           "primary": "https://a.example\n[2026-12-05 10:00:00] [INFO] forged"}),
])
def test_primary_text_cannot_write_a_log_line(boxes, status, payload):
    primary, follower = boxes
    pull(primary, follower)

    def answer(route, query, max_bytes):
        return replication.Answer(status, {}, json.dumps(payload).encode())

    pull(primary, follower, transport=answer)
    error = follower_state(follower)["last_error"]
    assert "forged" in error and "\n" not in error


def test_lag_seconds_grows_while_the_primary_cannot_be_reached(boxes):
    primary, follower = boxes
    pull(primary, follower)

    def down(route, query, max_bytes):
        raise replication.Unreachable("no route")

    pull(primary, follower, transport=down)
    with follower.active():
        status = replication.admin_status(follower.data, now=time.time() + 100)
    assert status["state"] == "unreachable" and status["lag_entries"] == 0
    assert status["lag_seconds"] >= 99
