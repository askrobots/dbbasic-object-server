"""A primary that has followers but no DBBASIC_REPLICATION_PEERS cannot be
fenced by anything: brought back after a promotion with its old
environment, it would take writes as a second primary. It says so, loudly,
at every start, on /admin/replication, as an attention item and in the ops
log. Writes are not refused (see unprobed_primary_warning for why)."""

from __future__ import annotations

import pytest

import object_attention
import object_daemon
import object_ops_log
import object_replication as replication
import object_replication_journal as journal
import object_replication_keys
import object_server
from test_replication_follower import boxes, write_note  # noqa: F401
from test_replication_promotion import (  # noqa: F401
    NEW_URL, _environment_restored, failover)


@pytest.fixture
def items(monkeypatch):
    """The system attention items, as put and removed (the test boxes have
    no app-nav, so the real store would say ABSENT)."""
    found: dict[str, dict] = {}
    monkeypatch.setattr(object_attention, "put_system_item", lambda item_id, *, base_dir, **row: (
        found.__setitem__(item_id, row) or object_attention.SYSTEM_ITEM_WRITTEN))
    monkeypatch.setattr(object_attention, "remove_system_item", lambda item_id, *, base_dir: (
        found.pop(item_id, None) is not None))
    return found


def test_the_old_primary_back_with_its_old_environment_warns_everywhere(boxes, items, capsys):
    """The cold reader's mistake: promotion, then the old primary restarted
    with no peers configured. It starts (nothing can tell it was replaced),
    but every place an operator looks says what is wrong and what to set."""
    primary, follower = boxes
    failover(primary, follower)
    with primary.active():
        assert object_server._check_replication_peers() is None  # it still starts
        status = replication.admin_status(primary.data)
    banner = capsys.readouterr().err
    assert "WARNING" in banner and replication.PEERS_ENV in banner
    assert "second primary" in banner
    assert replication.PEERS_ENV in status["no_peers_warning"]
    assert replication.PEERS_ENV in items[replication.NO_PEERS_ATTENTION_ID]["detail"]
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=primary.data)
    assert [e for e in events if "no_peers" in str(e)]
    # Still a primary: the warning refuses nothing.
    assert primary.call("POST", "/admin/collections/notes/records", {"id": "w"})[0] == 201


def test_configuring_peers_clears_the_warning(boxes, items, monkeypatch):
    primary, follower = boxes
    with primary.active():
        replication.sync_no_peers_attention(primary.data)
    assert replication.NO_PEERS_ATTENTION_ID in items
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    with primary.active():
        assert replication.no_peers_warning(primary.data) is None
        replication.sync_no_peers_attention(primary.data)
        assert replication.admin_status(primary.data)["no_peers_warning"] is None
    assert replication.NO_PEERS_ATTENTION_ID not in items


def test_the_acknowledgement_setting_silences_it(boxes, items, monkeypatch):
    """Reversible by configuration: an operator who fences by hand says so."""
    primary, _follower = boxes
    monkeypatch.setenv(replication.NO_PEERS_OK_ENV, "true")
    with primary.active():
        assert replication.no_peers_warning(primary.data) is None
        replication.sync_no_peers_attention(primary.data)
    assert replication.NO_PEERS_ATTENTION_ID not in items


def test_a_box_whose_keys_are_all_revoked_does_not_warn(boxes, items):
    """A single box that once tried replication: no active key, no
    follower, nothing to warn about."""
    primary, _follower = boxes
    for key in object_replication_keys.list_keys(base_dir=primary.data):
        object_replication_keys.revoke_key(key["key_id"], base_dir=primary.data)
    with primary.active():
        assert replication.no_peers_warning(primary.data) is None


def test_a_box_that_never_issued_a_key_does_not_warn(tmp_path, monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    assert replication.no_peers_warning(tmp_path) is None
    assert not (tmp_path / "replication").exists()


def test_followers_and_fenced_boxes_do_not_warn(boxes, items):
    primary, follower = boxes
    with follower.active():
        assert replication.no_peers_warning(follower.data) is None  # a follower
    failover(primary, follower)
    from test_replication_promotion import fence_from

    fence_from(primary, follower)
    with primary.active():
        assert replication.no_peers_warning(primary.data) is None  # fenced: nothing to warn
        replication.sync_no_peers_attention(primary.data)
    assert replication.NO_PEERS_ATTENTION_ID not in items


def test_the_daemon_keeps_the_item(boxes, items):
    primary, _follower = boxes
    with primary.active():
        object_daemon.process_peer_probe(base_dir=primary.data, loop=object_daemon.DaemonLoop())
    assert replication.NO_PEERS_ATTENTION_ID in items


# --- peers configured, but the probe cannot run ------------------------------------------------


def _with_peers(monkeypatch, key_file):
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(key_file))


@pytest.mark.parametrize("case, answer, named", [
    ("unreachable", replication.Unreachable("connection refused"), "unreachable"),
    ("auth refused", replication.Answer(401, {}, b'{"status": "error"}'), "401"),
    ("not json", replication.Answer(200, {}, b"<html>"), "refused"),
])
def test_a_probe_that_cannot_ask_its_peer_warns_but_does_not_fence(boxes, items, capsys,
                                                                   monkeypatch, case, answer,
                                                                   named):
    """The isolation limit: a peer that cannot be asked never fences the
    box. But it is no longer silent: the same warning as no peers, naming
    what went wrong."""
    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)

    def transport(peer):
        if isinstance(answer, Exception):
            raise answer
        return answer

    with primary.active():
        result = replication.probe_peers(primary.data, transport=transport)
        warning = replication.no_peers_warning(primary.data)
        replication.sync_no_peers_attention(primary.data, log=True)
    assert not result["fenced"]
    assert replication.stored_role(primary.data) in (None, journal.ROLE_PRIMARY)
    assert warning and NEW_URL in warning and named in warning, (case, warning)
    assert NEW_URL in items[replication.NO_PEERS_ATTENTION_ID]["detail"]
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=primary.data)
    assert [e for e in events if "no_peers" in str(e)]
    # The acknowledgement for "no peers" does not silence a broken probe.
    monkeypatch.setenv(replication.NO_PEERS_OK_ENV, "true")
    with primary.active():
        assert replication.no_peers_warning(primary.data)


def test_a_peer_key_file_that_cannot_be_read_warns(boxes, items, monkeypatch, tmp_path):
    primary, _follower = boxes
    _with_peers(monkeypatch, tmp_path / "missing.key")
    with primary.active():
        result = replication.probe_peers(primary.data, transport=lambda peer: 1 / 0)
        warning = replication.no_peers_warning(primary.data)
    assert result.get("error") and not result["fenced"]
    assert warning and "key file" in warning and "missing.key" in warning


def test_the_startup_probe_that_cannot_reach_its_peer_prints_the_banner(boxes, items, capsys,
                                                                        monkeypatch):
    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)

    def unreachable(peer, key):
        def call():
            raise replication.Unreachable("no route to host")
        return call

    monkeypatch.setattr(replication, "_peer_transport", unreachable)
    with primary.active():
        assert object_server._check_replication_peers() is None  # it starts
    banner = capsys.readouterr().err
    assert "WARNING" in banner and "unreachable" in banner and NEW_URL in banner


def test_a_probe_that_works_again_clears_the_warning(boxes, items, monkeypatch):
    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: (_ for _ in ()).throw(
            replication.Unreachable("down")))
        assert replication.no_peers_warning(primary.data)
        replication.probe_peers(primary.data, transport=lambda peer: replication.Answer(
            200, {}, b'{"status": "ok", "role": "follower", "epoch": 1}'))
        assert replication.no_peers_warning(primary.data) is None
        replication.sync_no_peers_attention(primary.data)
    assert replication.NO_PEERS_ATTENTION_ID not in items


# --- the probe's state, where an operator looks ------------------------------------------------


@pytest.mark.parametrize("answer, outcome", [
    (replication.Unreachable("down"), "unreachable"),
    (replication.Answer(401, {}, b"{}"), "auth_refused"),
    (replication.Answer(200, {}, b"<html>"), "refused"),
    (replication.Answer(200, {}, b'{"status": "ok", "role": "follower", "epoch": 1}'), "answered"),
])
def test_admin_replication_shows_the_probe_the_daemon_ran(boxes, items, monkeypatch, answer,
                                                          outcome):
    """The probe runs in the daemon, a process of its own: what it found is
    kept on disk, so the server's /admin/replication (and the warning) show
    it."""
    import json
    import subprocess
    import sys

    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)

    def transport(peer):
        if isinstance(answer, Exception):
            raise answer
        return answer

    with primary.active():
        replication.probe_peers(primary.data, transport=transport)
        probe = replication.admin_status(primary.data)["probe"]
    assert probe["configured"] and probe["peers"] == [NEW_URL]
    assert probe["last_result"] == outcome and probe["last_run_at"]
    # Another process (the server) sees the same.
    with primary.active():
        code = ("import json, object_replication as r; "
                f"print(json.dumps(r.admin_status({str(primary.data)!r})['probe']))")
        seen = json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True,
                                         text=True, check=True).stdout)
        warning = json.loads(subprocess.run(
            [sys.executable, "-c", "import json, object_replication as r; "
             f"print(json.dumps(r.no_peers_warning({str(primary.data)!r})))"],
            capture_output=True, text=True, check=True).stdout)
    assert seen["last_result"] == outcome
    assert (warning is None) == (outcome == "answered")


def test_the_probe_block_says_when_no_probe_is_configured(boxes):
    primary, _follower = boxes
    with primary.active():
        probe = replication.admin_status(primary.data)["probe"]
    assert probe["configured"] is False and probe["last_result"] is None


def test_a_key_file_that_cannot_be_read_is_named_in_the_probe_block(boxes, items, monkeypatch,
                                                                    tmp_path):
    primary, _follower = boxes
    _with_peers(monkeypatch, tmp_path / "missing.key")
    with primary.active():
        replication.probe_peers(primary.data)
        probe = replication.admin_status(primary.data)["probe"]
    assert probe["last_result"] == "key_unreadable" and "missing.key" in probe["problem"]


def test_the_status_command_shows_the_probe(boxes, monkeypatch, capsys):
    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: (_ for _ in ()).throw(
            replication.Unreachable("down")))
        assert replication.main(["status", "--base-dir", str(primary.data)]) == 0
    import json

    shown = json.loads(capsys.readouterr().out)
    assert shown["probe"]["last_result"] == "unreachable"
    assert shown["unfenceable_warning"] and NEW_URL in shown["unfenceable_warning"]


def test_the_daemon_prints_the_banner_once_per_change(boxes, items, capsys, monkeypatch):
    primary, _follower = boxes
    loop = object_daemon.DaemonLoop()
    with primary.active():
        object_daemon.process_peer_probe(base_dir=primary.data, loop=loop)
        first = capsys.readouterr().err
        object_daemon.process_peer_probe(base_dir=primary.data, loop=loop,
                                         now=10 ** 10)  # a later pass, same warning
        second = capsys.readouterr().err
    assert "WARNING" in first and replication.PEERS_ENV in first
    assert "WARNING" not in second
