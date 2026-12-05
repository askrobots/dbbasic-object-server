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
