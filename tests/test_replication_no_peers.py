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
        replication.probe_peers(primary.data, transport=lambda peer: _status("follower", 1))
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



# --- the review of the guard: evidence of a newer primary, a probe that stopped -------------


def _status(role, epoch, **more):
    import json

    return replication.Answer(200, {}, json.dumps({"status": "ok", "role": role, "epoch": epoch,
                                                   **more}).encode())


def test_a_newer_primary_that_cannot_fence_this_box_holds_its_writes(boxes, items,
                                                                     monkeypatch):
    """Review w1: the bare status a key that can read nothing gets, primary
    at a higher epoch with no starting seq. Certain evidence of another
    primary: writes are refused (409 newer_primary_seen, naming it) until a
    person fences this box or confirms it is the primary."""
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        result = replication.probe_peers(primary.data,
                                         transport=lambda peer: _status("primary", 3))
        probe = replication.admin_status(primary.data)["probe"]
        warning = replication.no_peers_warning(primary.data)
        replication.sync_no_peers_attention(primary.data)
    assert not result["fenced"] and probe["last_result"] == "newer_primary"
    assert warning and NEW_URL in warning and "epoch 3" in warning
    seen = journal.read_state(primary.data)["newer_primary_seen"]
    assert seen["peer"] == NEW_URL and seen["epoch"] == 3
    status, _h, payload = primary.call("POST", "/admin/collections/notes/records", {"id": "x"})
    assert status == 409 and payload["code"] == "newer_primary_seen"
    assert payload["primary"] == NEW_URL and payload["epoch"] == 3
    with primary.active():
        assert not replication.may_react(primary.data)
    # Not replicated: still taken, as on a fenced box.
    assert primary.call("POST", "/admin/collections/plain/records", {"id": "p"})[0] == 201
    # The person who knows better says so; writes resume.
    with primary.active():
        assert replication.main(["confirm-primary", "--base-dir", str(primary.data)]) == 1
        assert replication.main(["confirm-primary", "--base-dir", str(primary.data),
                                 "--yes"]) == 0
    assert "newer_primary_seen" not in journal.read_state(primary.data)
    assert primary.call("POST", "/admin/collections/notes/records", {"id": "x"})[0] == 201


def test_fencing_by_hand_ends_the_hold(boxes, items, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: _status("primary", 3))
        replication.fence(primary.data, epoch=3, primary=NEW_URL,
                          started_after_seq=journal.head_seq(primary.data), floors={})
    state = journal.read_state(primary.data)
    assert state["role"] == "fenced" and "newer_primary_seen" not in state


def test_a_newer_primary_whose_fence_is_refused_holds_writes_too(boxes, items, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)

    def refused(*args, **kwargs):
        raise replication.PromotionRefused("not_fenced", "refused for the test")

    monkeypatch.setattr(replication, "fence", refused)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: _status(
            "primary", 3, epoch_started_after_seq=1, epoch_chain=None))
    assert journal.read_state(primary.data)["newer_primary_seen"]["epoch"] == 3


@pytest.mark.parametrize("answer", [
    _status("primary", 1),                     # the same epoch: a split, reported, not held
    _status("primary", 0),                     # lower
    _status("follower", 9),                    # not a primary
    _status("primary", True),                  # not an epoch
    _status("primary", "3"),
    replication.Answer(401, {}, b"{}"),        # not authenticated
    replication.Answer(200, {}, b"<html>"),
])
def test_nothing_short_of_a_newer_primary_holds_writes(boxes, items, monkeypatch, answer):
    """A healthy restart, a peer that is down or refuses the key, or an
    answer that is not a status never stops writes."""
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: answer)
    assert "newer_primary_seen" not in (journal.read_state(primary.data) or {})
    assert primary.call("POST", "/admin/collections/notes/records", {"id": "ok"})[0] == 201


def test_unreachable_does_not_hold_writes(boxes, items, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: (_ for _ in ()).throw(
            replication.Unreachable("down")))
    assert primary.call("POST", "/admin/collections/notes/records", {"id": "ok"})[0] == 201


def test_a_probe_that_stopped_running_is_a_failing_probe(boxes, items, monkeypatch):
    """Review w1: a 30-day-old `answered`, or no record at all once this
    process has been up longer than three probe intervals, is not proof of
    anything: the daemon may be down."""
    import time

    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, now=time.time() - 30 * 86400,
                                transport=lambda peer: _status("follower", 1))
        stale = replication.no_peers_warning(primary.data)
        (journal.replication_dir(primary.data) / replication.PROBE_FILE).unlink()
        monkeypatch.setattr(replication, "_PROCESS_STARTED", time.time())
        young = replication.no_peers_warning(primary.data)  # just started: not yet
        monkeypatch.setattr(replication, "_PROCESS_STARTED", time.time() - 3600)
        missing = replication.no_peers_warning(primary.data)
        (journal.replication_dir(primary.data) / replication.PROBE_FILE).write_text("{garb")
        garbage = replication.no_peers_warning(primary.data)
        replication.probe_peers(primary.data, transport=lambda peer: _status("follower", 1))
        fresh = replication.no_peers_warning(primary.data)
    assert stale and "not run since" in stale and "daemon" in stale
    assert young is None
    assert missing and "daemon" in missing
    assert garbage and "probe.json" in garbage
    assert fresh is None


def test_what_a_peer_says_is_checked_and_capped_before_it_is_shown(boxes, items, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: _status("x" * 5000, 10 ** 40))
        shown = replication.admin_status(primary.data)["probe"]
    import json

    text = json.dumps(shown)
    assert "x" * 100 not in text and str(10 ** 40) not in text
    assert shown["last_peers"][NEW_URL]["role"] is None


def test_the_probe_record_is_written_whole_and_synced(boxes, items, monkeypatch):
    import os

    primary, follower = boxes
    _with_peers(monkeypatch, follower.key_file)
    import stat

    synced, real = [], os.fsync
    monkeypatch.setattr(replication.os, "fsync", lambda fd: synced.append(
        stat.S_ISREG(os.fstat(fd).st_mode)) or real(fd))
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: _status("follower", 1))
    assert True in synced  # the file itself, not only its directory
    assert not [p for p in journal.replication_dir(primary.data).iterdir()
                if p.name.endswith(".tmp")]



def test_the_journal_holds_only_for_a_higher_epoch(boxes):
    primary, _follower = boxes
    write_note(primary, "n1")
    epoch = journal.read_state(primary.data)["epoch"]
    for lower in (epoch, epoch - 1):
        assert not journal.hold_for_newer_primary(primary.data, {"peer": NEW_URL, "epoch": lower})
    assert "newer_primary_seen" not in journal.read_state(primary.data)
    assert journal.hold_for_newer_primary(primary.data, {"peer": NEW_URL, "epoch": epoch + 1})


# --- the hold covers everything that moves the epoch or replicated data (review repl-29) ---------


def _held(primary, follower, monkeypatch, epoch=2):
    write_note(primary, "n1")
    _with_peers(monkeypatch, follower.key_file)
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: _status("primary", epoch))
    assert journal.read_state(primary.data).get("newer_primary_seen")


def test_a_restore_while_held_changes_nothing(boxes, items, monkeypatch, tmp_path):
    """Review w2: a restore went through on a held box, removed a note and
    moved its epoch past the new primary's, whose probe then fenced
    ITSELF. Now it is refused before any file changes."""
    import object_backup
    from test_replication_follower import files_of
    from test_replication_promotion import ids

    primary, follower = boxes
    write_note(primary, "n0")
    archive = tmp_path / "before.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=tmp_path / "objects",
                                        data_dir=primary.data)
    _held(primary, follower, monkeypatch)
    before, epoch = files_of(primary), journal.read_state(primary.data)["epoch"]
    with primary.active(), pytest.raises(Exception) as refused:
        object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects",
                                             data_dir=primary.data, overwrite=True)
    assert "newer" in str(refused.value) or "epoch 2" in str(refused.value)
    assert files_of(primary) == before and "n1" in ids(primary)
    assert journal.read_state(primary.data)["epoch"] == epoch


def test_the_http_restore_route_refuses_while_held(boxes, items, monkeypatch):
    import object_server

    primary, follower = boxes
    _held(primary, follower, monkeypatch)
    monkeypatch.setenv(object_server.PACKAGE_RESTORE_ENABLED_ENV, "true")
    status, _h, payload = primary.call("POST", "/packages/anything/restore",
                                       {"restore_point": "x"})
    assert status == 409 and payload["code"] == "newer_primary_seen"


def test_no_epoch_moves_while_held(boxes, items, monkeypatch):
    """Every journal writer that moves the epoch refuses: bump_epoch (any
    caller), the item-less marker path, leaving replication."""
    primary, follower = boxes
    _held(primary, follower, monkeypatch)
    epoch = journal.read_state(primary.data)["epoch"]
    with pytest.raises(journal.NewerPrimarySeenError):
        journal.bump_epoch(primary.data, "restore")
    view = journal._view(primary.data)
    with journal._journal_lock(primary.data), pytest.raises(journal.NewerPrimarySeenError):
        journal._append_locked(primary.data, view, [])
    with pytest.raises(journal.NewerPrimarySeenError):
        journal.leave_to_primary(primary.data)
    with primary.active(), pytest.raises((replication.LeaveRefused,
                                          journal.NewerPrimarySeenError)):
        replication.leave_replication(primary.data)
    state = journal.read_state(primary.data)
    assert state["epoch"] == epoch and state.get("newer_primary_seen")


def test_the_server_counts_a_held_box_as_not_the_primary(boxes, items, monkeypatch):
    import object_server

    primary, follower = boxes
    _held(primary, follower, monkeypatch)
    with primary.active():
        assert object_server._replication_not_primary_here()
        assert replication.held_for_newer_primary(primary.data)


def test_confirm_primary_says_the_lasting_fix_is_the_peer_setting(boxes, items, monkeypatch,
                                                                  capsys):
    primary, follower = boxes
    _held(primary, follower, monkeypatch)
    with primary.active():
        assert replication.main(["confirm-primary", "--base-dir", str(primary.data),
                                 "--yes"]) == 0
    said = capsys.readouterr().out
    assert replication.PEERS_ENV in said and "next probe" in said
    with primary.active():  # and indeed: the next probe holds again
        replication.probe_peers(primary.data, transport=lambda peer: _status("primary", 9))
    assert journal.read_state(primary.data)["newer_primary_seen"]["epoch"] == 9


def test_a_pruning_restore_while_held_deletes_nothing_first(boxes, items, monkeypatch, tmp_path):
    """The restore's preflight refuses before its prune deletes anything."""
    import object_backup

    primary, follower = boxes
    objects = tmp_path / "restore-objects"
    objects.mkdir()
    write_note(primary, "n0")
    archive = tmp_path / "before.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=objects, data_dir=primary.data)
    (objects / "added_since.py").write_text("# not in the backup\n")
    _held(primary, follower, monkeypatch)
    with primary.active(), pytest.raises(object_backup.BackupRestoreError):
        object_backup.restore_runtime_backup(archive, objects_dir=objects, data_dir=primary.data,
                                             overwrite=True, prune_extra=True)
    assert (objects / "added_since.py").exists()
