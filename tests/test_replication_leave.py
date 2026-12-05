"""A follower box with replication switched off, and the one way out
(object_replication.leave_replication, `python -m object_replication leave`).

Found in review: with DBBASIC_ENABLE_REPLICATION off nothing read
state.json, so a follower box ran as a primary: every reaction ran, and a
write to a followed collection was stored locally and unjournalled, the
copy drifting with no one told. The stored role is now read whatever the
flag says; only `leave`, run by a person, makes such a box a primary.
"""

from __future__ import annotations

import os
import time

import pytest

import object_daemon
import object_daemon_status
import object_ops_log
import object_records
import object_replication as replication
import object_replication_journal as journal
import object_server
from test_replication_daemon import PRIMARY_ORDER, _spy_on_every_pass
from test_replication_follower import boxes, pull, write_note  # noqa: F401


def _flag_off(monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "false")


def _as_follower(primary, follower):
    write_note(primary, "n1", "hello")
    pull(primary, follower)
    assert journal.read_state(follower.data)["role"] == "follower"


def test_a_follower_box_with_replication_off_refuses_to_start(boxes, monkeypatch, capsys):
    primary, follower = boxes
    _as_follower(primary, follower)
    _flag_off(monkeypatch)
    with follower.active():
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        with pytest.raises(SystemExit) as stopped:
            object_daemon._follower_settings_or_exit(follower.data)
        refusal = object_server._check_replication_settings()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "replication is off" in err and "object_replication leave" in err
    assert refusal and "state.json" in refusal and "leave" in refusal


def test_a_follower_box_with_replication_off_runs_no_reaction(boxes, monkeypatch):
    primary, follower = boxes
    _as_follower(primary, follower)
    _flag_off(monkeypatch)
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        loop = object_daemon.DaemonLoop()
        object_daemon.run_passes(follower.data, object(), loop)
    assert calls == ["_beat", "cleanup_ratelimit"]
    assert "replication is off" in loop.held


def test_a_box_that_never_replicated_is_unchanged_with_the_flag_off(tmp_path, monkeypatch):
    """No state file: every pass, no refusal, and nothing written under
    replication/."""
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    _flag_off(monkeypatch)
    monkeypatch.delenv(replication.FOLLOWER_OF_ENV, raising=False)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    calls = _spy_on_every_pass(monkeypatch)
    assert object_daemon._follower_settings_or_exit(data) is None
    assert object_server._check_replication_settings() is None
    object_daemon.run_passes(data, object(), object_daemon.DaemonLoop())
    assert calls == PRIMARY_ORDER
    assert not (data / "replication").exists()


def test_after_leave_the_box_starts_and_runs_as_a_primary(boxes, monkeypatch):
    primary, follower = boxes
    _as_follower(primary, follower)
    epoch = journal.read_state(follower.data)["epoch"]
    with follower.active():
        result = replication.leave_replication(follower.data)
    state = journal.read_state(follower.data)
    assert state["role"] == "primary" and state.get("primary") is None
    assert result["epoch"] == state["epoch"] > epoch
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data)
    assert [e for e in events if "left_replication" in str(e)]
    _flag_off(monkeypatch)
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        os.environ.pop(replication.FOLLOWER_OF_ENV)
        assert object_daemon._follower_settings_or_exit(follower.data) is None
        assert object_server._check_replication_settings() is None
        object_daemon.run_passes(follower.data, object(), object_daemon.DaemonLoop())
        object_records.create_collection_record("notes", {"id": "mine", "title": "x"},
                                                base_dir=follower.data)
    assert calls == PRIMARY_ORDER


def test_leave_is_refused_while_a_daemon_beats(boxes):
    primary, follower = boxes
    _as_follower(primary, follower)
    (follower.data / object_daemon_status.DAEMON_HEARTBEAT_NAME).write_text("{}")
    with follower.active(), pytest.raises(replication.LeaveRefused, match="daemon beat"):
        replication.leave_replication(follower.data)
    with follower.active():
        later = time.time() + replication.LEAVE_QUIET_SECONDS + 1
        assert replication.leave_replication(follower.data, now=later)["role"] == "primary"


def test_leave_is_refused_while_a_pull_holds_the_data(boxes):
    primary, follower = boxes
    _as_follower(primary, follower)
    with follower.active(), replication._pull_lock(follower.data) as mine:
        assert mine
        with pytest.raises(replication.LeaveRefused, match="pull or digest"):
            replication.leave_replication(follower.data)
    assert journal.read_state(follower.data)["role"] == "follower"


def test_leave_without_yes_changes_nothing(boxes, capsys):
    primary, follower = boxes
    _as_follower(primary, follower)
    with follower.active():
        assert replication.main(["leave", "--base-dir", str(follower.data)]) == 1
    assert journal.read_state(follower.data)["role"] == "follower"
    with follower.active():
        assert replication.main(["leave", "--base-dir", str(follower.data), "--yes"]) == 0
    assert journal.read_state(follower.data)["role"] == "primary"
    assert "left replication" in capsys.readouterr().out


def test_leave_refuses_a_primary(boxes):
    primary, _follower = boxes
    write_note(primary, "n1")
    with primary.active(), pytest.raises(replication.LeaveRefused, match="nothing to leave"):
        replication.leave_replication(primary.data)


@pytest.mark.parametrize("mark", ["\x85", " ", " ", "\x9b"])
def test_c1_and_unicode_line_separators_are_stripped(mark):
    text = replication._printable(f"code{mark}[ERROR] forged", 80)
    assert mark not in text and "forged" in text
