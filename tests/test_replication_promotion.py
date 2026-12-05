"""Promotion, fencing and rejoining (object_replication, replication plan
phase 6). In process: boxes are data directories reached through the real
ASGI app (tests/test_replication_follower.py's fixtures).

This is the phase where a mistake loses data, so each test states one claim
that, if false, would: a write the new primary never got and nobody can find,
a write applied twice, a box that takes writes in an epoch that is over, or
a reaction run twice. Every claim here was checked to fail with its fix
taken out.
"""

from __future__ import annotations

import json
import os
import tarfile
import threading
import time
from pathlib import Path

import pytest

import object_backup
import object_change_dispatch
import object_daemon
import object_device_tokens
import object_ops_log
import object_packages
import object_record_changes
import object_records
import object_replication as replication
import object_replication_journal as journal
import object_schedule
import object_server
from test_object_server import auth_headers
from test_replication_follower import (  # noqa: F401
    PRIMARY_URL, Box, _make_data, boxes, files_of, follower_state, pull, transport_to,
    write_event, write_note)

NEW_URL = "https://new-primary.test"
THIRD_URL = "https://third.test"


# --- helpers --------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _environment_restored():
    """Box.active() swaps os.environ; two threads doing it at once (the
    in-flight pull test) can leave one box's settings behind."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def caught_up(primary, follower, *ids):
    for record_id in ids:
        write_note(primary, record_id)
    assert pull(primary, follower)["state"] == "ok"


def promote(follower, **kwargs):
    kwargs.setdefault("expected_epoch", follower_state(follower)["epoch"])
    kwargs.setdefault("primary_is_stopped", True)
    with follower.active():
        return replication.promote(follower.data, **kwargs)


def as_primary(box):
    """The operator's second step: the follower settings are unset."""
    box.env[replication.FOLLOWER_OF_ENV] = None
    box.env[replication.FOLLOWER_KEY_FILE_ENV] = None
    return box


def entries(box):
    return [entry for _line, entry in journal.read_entries(box.data)]


def ids(box, collection="notes"):
    return sorted(row["id"] for row in object_records.read_collection_records(
        collection, base_dir=box.data))


def new_follower(tmp_path, name, primary, *, url):
    """A further follower of ``primary`` (reached as ``url``), with its own key."""
    key_file = tmp_path / "secrets" / f"{name}.key"
    box = Box(_make_data(tmp_path / name), {
        replication.FOLLOWER_OF_ENV: url, replication.FOLLOWER_KEY_FILE_ENV: str(key_file)})
    give_key(primary, box, key_file)
    return box


def give_key(primary, box, key_file=None):
    status, _h, issued = primary.call("POST", "/admin/replication/keys",
                                      {"name": "f", "collections": ["events", "notes",
                                                                    "@device_tokens"]})
    assert status == 201, issued
    key_file = key_file or Path(box.env[replication.FOLLOWER_KEY_FILE_ENV])
    replication.write_key_file(key_file, issued["key"])
    box.key = issued["key"]


def fence_from(old, new):
    """Fence ``old`` with what ``new``'s status says, as its probe would."""
    status = new.call("GET", "/replication/status")[2]
    with old.active():
        return replication.fence(old.data, epoch=status["epoch"], primary=NEW_URL,
                                 started_after_seq=status["epoch_started_after_seq"],
                                 chain=status["epoch_chain"], floors=status["epoch_floors"],
                                 how="peer_probe")


def failover(primary, follower, *, tail=("t1", "t2", "t3")):
    """The usual story: caught up, then writes the follower never sees, then
    a promotion. Returns the tail's seqs on the old primary."""
    caught_up(primary, follower, "a1", "a2")
    head = journal.head_seq(primary.data)
    for record_id in tail:
        write_note(primary, record_id)
    promote(follower)
    as_primary(follower)
    return list(range(head + 1, journal.head_seq(primary.data) + 1))


# --- promotion ------------------------------------------------------------------------------


def test_promotion_continues_the_old_primarys_numbering_in_a_new_epoch(boxes):
    """The marker is the follower's position + 1, chained to the hash of the
    last old-primary entry it holds: a follower of the old primary can be
    checked against it, and seq never repeats across epochs."""
    primary, follower = boxes
    caught_up(primary, follower, "n1", "n2")
    position = follower_state(follower)
    result = promote(follower)
    assert result["role"] == "primary" and result["epoch"] == position["epoch"] + 1
    assert result["started_after_seq"] == position["seq"]
    marker = entries(follower)[0]
    assert (marker["seq"], marker["prev"], marker["kind"]) == (
        position["seq"] + 1, position["chain"], "epoch")
    assert marker["body"] == {"epoch": result["epoch"], "started_after_seq": position["seq"],
                              "reason": "promote"}
    as_primary(follower)
    write_note(follower, "after")
    assert [e["seq"] for e in entries(follower)] == [position["seq"] + 1, position["seq"] + 2]
    assert journal.verify_chain(follower.data)["first_prev"] == position["chain"]
    assert ids(follower) == ["after", "n1", "n2"]


def test_a_stale_epoch_cursor_is_answered_410_with_the_new_epoch(boxes, tmp_path):
    primary, follower = boxes
    third = new_follower(tmp_path, "third", primary, url=PRIMARY_URL)
    caught_up(primary, follower, "n1")
    assert pull(primary, third)["state"] == "ok"
    old = follower_state(third)
    promote(follower)
    as_primary(follower)
    give_key(follower, third)
    status, _h, payload = follower.call(
        "GET", "/replication/changes", headers=[("authorization", f"Bearer {third.key}")],
        query=f"after={old['seq']}&epoch={old['epoch']}&chain={old['chain']}")
    assert status == 410 and payload["error"] == "cursor_gone"
    assert payload["epoch"] == old["epoch"] + 1


def test_promotion_needs_the_person_to_say_the_primary_is_stopped(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    for said in (False, None, "yes", 1):
        with pytest.raises(replication.PromotionRefused) as refused:
            promote(follower, primary_is_stopped=said)
        assert refused.value.code == "confirmation_required"
    assert journal.read_state(follower.data)["role"] == "follower"


@pytest.mark.parametrize("change,code", [
    ({"state": replication.STATE_DIVERGED, "divergence": {"seq": 1}}, "not_promotable"),
    ({"state": replication.STATE_SCHEMA_MISMATCH}, "not_promotable"),
    ({"state": replication.STATE_RESEEDING}, "no_position"),
    ({"reseed_started": True}, "no_position"),
    ({"seq": None}, "no_position"),
])
def test_a_follower_without_a_whole_copy_is_not_promoted(boxes, change, code):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    state = follower_state(follower)
    state.update(change)
    replication._save(follower.data, state)
    with pytest.raises(replication.PromotionRefused) as refused:
        promote(follower)
    assert refused.value.code == code
    assert journal.read_state(follower.data)["role"] == "follower"
    assert not journal._segments(follower.data)


def test_force_promotes_a_diverged_follower_but_never_one_mid_reseed(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    state = follower_state(follower)
    state.update(state=replication.STATE_RESEEDING)
    replication._save(follower.data, state)
    with pytest.raises(replication.PromotionRefused):
        promote(follower, force=True)
    state.update(state=replication.STATE_DIVERGED)
    replication._save(follower.data, state)
    assert promote(follower, force=True)["role"] == "primary"


def test_the_expected_epoch_must_be_the_followers(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    with pytest.raises(replication.PromotionRefused) as refused:
        promote(follower, expected_epoch=follower_state(follower)["epoch"] + 1)
    assert refused.value.code == "epoch_differs"


def test_only_a_follower_is_promoted(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    with pytest.raises(replication.PromotionRefused) as refused:
        with primary.active():
            replication.promote(primary.data, expected_epoch=1, primary_is_stopped=True)
    assert refused.value.code == "not_follower"


def test_promoting_again_is_a_no_op(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    first = promote(follower)
    again = promote(follower, expected_epoch=first["epoch"] - 1)
    assert again["already"] and again["epoch"] == first["epoch"]
    assert len([e for e in entries(follower) if e["kind"] == "epoch"]) == 1


# --- the state file decides the role ----------------------------------------------------------


def test_after_promotion_the_follower_environment_refuses_to_start(boxes, capsys):
    """state.json decides; the environment that disagrees refuses, and the
    refusal says exactly what to change."""
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    promote(follower)
    with follower.active():
        refusal = object_server._check_replication_settings()
        with pytest.raises(SystemExit):
            object_daemon._follower_settings_or_exit(follower.data)
        mode, why = replication.daemon_mode(follower.data)
    assert refusal and f"Unset {replication.FOLLOWER_OF_ENV}" in refusal
    assert "promoted to primary" in refusal
    assert mode == replication.MODE_HELD and "promoted" in why
    # It did not demote itself.
    assert journal.read_state(follower.data)["role"] == "primary"
    as_primary(follower)
    with follower.active():
        assert object_server._check_replication_settings() is None
        assert replication.daemon_mode(follower.data)[0] == replication.MODE_PRIMARY


def test_a_promoted_box_still_refuses_writes_until_the_environment_changes(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    promote(follower)
    status, _h, payload = follower.call("POST", "/admin/collections/notes/records",
                                        {"id": "early", "title": "t"})
    assert status == 409
    assert "early" not in ids(follower)


def test_a_fenced_box_starts_read_only_and_its_daemon_holds(boxes):
    """It starts (its own workers fence one another at boot: refusing would
    kill the second), takes no write, runs no reaction; only rejoin makes
    it a follower."""
    primary, follower = boxes
    failover(primary, follower)
    fence_from(primary, follower)
    with primary.active():
        assert object_server._check_replication_settings() is None
        mode, why = replication.daemon_mode(primary.data)
    assert mode == replication.MODE_HELD and "fenced" in why and "rejoin" in why
    assert NEW_URL in why
    status, _h, payload = primary.call("POST", "/admin/collections/notes/records", {"id": "x"})
    assert status == 409 and payload["primary"] == NEW_URL
    # Replication turned off does not make it a primary either.
    primary.env[journal.ENABLE_ENV] = "false"
    with primary.active():
        assert "fenced" in object_server._check_replication_settings()
    primary.env[journal.ENABLE_ENV] = "true"
    # With the follower settings set too (but no rejoin), still refused.
    primary.env[replication.FOLLOWER_OF_ENV] = NEW_URL
    primary.env[replication.FOLLOWER_KEY_FILE_ENV] = "/nonexistent/key"
    with primary.active():
        refusal = object_server._check_replication_settings()
    assert refusal and "rejoin" in refusal


def test_an_unreadable_state_file_names_the_file_and_the_hand_repair(boxes, capsys):
    """Ledger repl-5: `leave` cannot read the file either, so pointing to it
    was a dead end. The refusal names the file and what to write in it."""
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    path = journal.replication_dir(follower.data) / journal.STATE_FILE
    path.write_text("{not json")
    journal.forget()
    replication._ROLE_CACHE.clear()
    with follower.active():
        refusal = object_server._check_replication_settings()
        mode, why = replication.daemon_mode(follower.data)
    for text in (refusal, why):
        assert str(path) in text
        assert "by hand" in text and '"role"' in text and '"epoch"' in text
        assert "object_replication leave" not in text
    assert mode == replication.MODE_HELD
    # The same with replication off.
    follower.env[journal.ENABLE_ENV] = "false"
    with follower.active():
        refusal = object_server._check_replication_settings()
    assert refusal and str(path) in refusal and "object_replication leave" not in refusal


# --- the pending entry: crash between storing and the position ---------------------------------


def _killed(monkeypatch, *, at_save=None, at_apply=False):
    """Make the pull die as a kill -9 would: from the chosen moment on,
    nothing more reaches follower.json (every later save fails too)."""
    dead = {"now": False}
    real_save, real_apply = replication._save, replication.apply_entry

    def save(base_dir, state):
        if dead["now"] or (at_save is not None and at_save(state)):
            dead["now"] = True
            raise OSError("killed")
        return real_save(base_dir, state)

    def apply(*args, **kwargs):
        dead["now"] = True
        raise OSError("killed")

    monkeypatch.setattr(replication, "_save", save)
    if at_apply:
        monkeypatch.setattr(replication, "apply_entry", apply)


def test_an_entry_stored_before_a_crash_is_counted_at_promotion(boxes, monkeypatch):
    """The follower stored the entry and died before writing its position.
    Promotion must start after that entry, or the old primary's set-aside
    would hold a write the new primary already has."""
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    write_note(primary, "n2")
    head = journal.head_seq(primary.data)
    with monkeypatch.context() as patched:
        _killed(patched, at_save=lambda state: state.get("seq") == head)
        pull(primary, follower)
    position = follower_state(follower)
    assert position["seq"] == head - 1 and position["state"] == "ok"
    assert "n2" in ids(follower)  # stored, but the position does not count it
    result = promote(follower)
    assert result["started_after_seq"] == head
    as_primary(follower)
    tail = fence_from(primary, follower)["set_aside"]
    assert tail["count"] == 0 and tail["exact"]


def test_an_entry_not_stored_before_a_crash_is_not_counted(boxes, monkeypatch):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    write_note(primary, "n2")
    with monkeypatch.context() as patched:
        _killed(patched, at_apply=True)
        pull(primary, follower)
    position = follower_state(follower)
    assert position["pending"]["seq"] == position["seq"] + 1 and position["state"] == "ok"
    assert "n2" not in ids(follower)
    result = promote(follower)
    assert result["started_after_seq"] == position["seq"]
    as_primary(follower)
    tail = fence_from(primary, follower)["set_aside"]
    assert tail["count"] == 1 and tail["exact"]


# --- promotion during an in-flight pull ---------------------------------------------------------


def test_promotion_waits_for_a_pull_in_flight_and_starts_after_it(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    for index in range(3):
        write_note(primary, f"late{index}")
    inside, release = threading.Event(), threading.Event()
    real = transport_to(primary, follower.key)

    def slow(route, query, max_bytes):
        answer = real(route, query, max_bytes)
        if route == "changes":
            inside.set()
            release.wait(10)
        return answer

    puller = threading.Thread(target=lambda: pull(primary, follower, transport=slow))
    puller.start()
    assert inside.wait(10)
    # While the pull holds its lock, a short wait is refused and changes nothing.
    with pytest.raises(replication.PromotionRefused) as refused:
        promote(follower, wait_seconds=0.2)
    assert refused.value.code == "busy"
    assert journal.read_state(follower.data)["role"] == "follower"
    done = {}
    promoter = threading.Thread(target=lambda: done.update(promote(follower, wait_seconds=10)))
    promoter.start()
    time.sleep(0.3)
    release.set()
    puller.join(10)
    promoter.join(10)
    assert done["started_after_seq"] == journal.head_seq(primary.data)
    assert {"late0", "late1", "late2"} <= set(ids(follower))
    # A pull started after the promotion stores nothing.
    write_note(primary, "never")
    assert pull(primary, follower)["state"] == replication.STATE_MISCONFIGURED
    assert "never" not in ids(follower)


# --- crash at each step of promote --------------------------------------------------------------


def test_a_crash_between_the_state_and_the_marker_is_finished_by_promote_again(boxes, monkeypatch):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    epoch = follower_state(follower)["epoch"]
    real = journal._append_locked

    def no_marker(base_dir, view, items):
        raise OSError("killed")

    monkeypatch.setattr(journal, "_append_locked", no_marker)
    with pytest.raises(OSError):
        promote(follower)
    monkeypatch.setattr(journal, "_append_locked", real)
    state = journal.read_state(follower.data)
    assert state["role"] == "primary" and journal.promotion_incomplete(state)
    assert not journal._segments(follower.data)
    # Half done: no write, no reaction, no start.
    as_primary(follower)
    status, _h, _p = follower.call("POST", "/admin/collections/notes/records", {"id": "x"})
    assert status == 409
    with follower.active():
        assert "did not finish" in object_server._check_replication_settings()
        assert replication.daemon_mode(follower.data)[0] == replication.MODE_HELD
    result = promote(follower, expected_epoch=epoch)
    assert result["resumed"] and not journal.promotion_incomplete(journal.read_state(follower.data))
    assert [e["kind"] for e in entries(follower)] == ["epoch"]
    write_note(follower, "now")
    assert "now" in ids(follower)


def test_a_crash_while_setting_the_reaction_cursors_is_finished_by_promote_again(boxes,
                                                                              monkeypatch):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    epoch = follower_state(follower)["epoch"]

    def dying(*_args, **_kwargs):
        raise OSError("killed")

    with monkeypatch.context() as patched:
        patched.setattr(replication, "set_reaction_cursors", dying)
        with pytest.raises(OSError):
            promote(follower)
    assert journal.promotion_incomplete(journal.read_state(follower.data))
    as_primary(follower)
    with follower.active():
        assert replication.daemon_mode(follower.data)[0] == replication.MODE_HELD
    promote(follower, expected_epoch=epoch)
    with follower.active():
        assert replication.daemon_mode(follower.data)[0] == replication.MODE_PRIMARY
    assert len([e for e in entries(follower) if e["kind"] == "epoch"]) == 1


# --- reactions: exactly once across the promotion -----------------------------------------------


def test_nothing_before_the_promotion_is_dispatched_again(boxes, monkeypatch):
    """The old primary dispatched every change line the follower holds; the
    promoted box's first passes dispatch only its own writes."""
    primary, follower = boxes
    pull(primary, follower)  # the first pull seeds (rows only); change lines come after it
    caught_up(primary, follower, "n1", "n2", "n3")
    # The old primary's clock ran ahead: its lines are stamped in the future.
    log = object_record_changes.record_changes_file("notes", base_dir=follower.data)
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    lines[-1]["timestamp"] = "2099-01-01T00:00:00+00:00"
    log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    promote(follower)
    as_primary(follower)
    cursor = (follower.data / object_change_dispatch.CURSOR_FILE_NAME).read_text()
    assert cursor == "2099-01-01T00:00:00+00:00"
    assert (follower.data / object_change_dispatch.NOTIFY_CURSOR_NAME).read_text() == cursor
    assert object_change_dispatch.NOTIFY_CURSOR_NAME == object_daemon.NOTIFY_CURSOR_NAME
    seen = []
    monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    monkeypatch.setattr(object_change_dispatch, "_collections_with_record_handlers",
                        lambda index: ["notes"])
    monkeypatch.setattr(object_change_dispatch.object_handlers, "build_index",
                        lambda roots: {"notes.record.created": ["probe_reader"]})
    monkeypatch.setattr(object_change_dispatch, "execute_object",
                        lambda runtime, request, roots: seen.append(request.payload) or
                        type("R", (), {"ok": True, "error": None})())
    with follower.active():
        for _ in range(3):
            object_change_dispatch.dispatch_pending(base_dir=follower.data)
    assert seen == []


def test_the_follower_daemon_never_dispatched_before_promotion(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    assert not (follower.data / object_change_dispatch.CURSOR_FILE_NAME).exists()


def test_overdue_schedules_are_moved_on_not_run(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    now = int(time.time())
    object_schedule.schedule("probe_reader", "tick", 60, base_dir=follower.data, now=now - 3600)
    manager = object_schedule._manager(follower.data)
    manager.modify(lambda state: state.update({"task_once": json.dumps(
        {"id": "once", "type": "onetime", "status": "active", "next_run": now - 10,
         "schedule": "2020-01-01T00:00:00Z", "object_id": "probe_reader"})}))
    promote(follower)
    import object_state

    rows = dict(object_schedule._rows(object_state.get_object_state(
        object_schedule.SCHEDULER_OBJECT_ID, follower.data)))
    tick = rows[object_schedule.task_key("probe_reader", "tick")]
    assert tick["next_run"] >= now + 60 - 5
    assert rows["task_once"]["status"] == "paused"


def test_the_daemon_runs_no_reaction_until_the_promotion_is_complete(boxes, monkeypatch):
    from test_replication_daemon import _spy_on_every_pass

    primary, follower = boxes
    caught_up(primary, follower, "n1")
    with monkeypatch.context() as patched:
        patched.setattr(replication, "set_reaction_cursors",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            promote(follower)
    as_primary(follower)
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        object_daemon.run_passes(follower.data, object(), object_daemon.DaemonLoop())
    assert calls == ["_beat", "cleanup_ratelimit"]


# --- fencing and the set-aside --------------------------------------------------------------


def test_the_set_aside_is_exactly_the_unreplicated_tail(boxes):
    primary, follower = boxes
    tail = failover(primary, follower)
    before = {p.name: p.read_bytes() for p in journal._segments(primary.data)}
    lines = {e["seq"]: line for line, e in journal.read_entries(primary.data)}
    result = fence_from(primary, follower)
    aside = result["set_aside"]
    assert aside["exact"] and aside["count"] == len(tail) == 3
    assert (aside["first_seq"], aside["last_seq"]) == (tail[0], tail[-1])
    stored = (journal.replication_dir(primary.data) / aside["file"]).read_bytes()
    assert stored == b"".join(lines[seq] + b"\n" for seq in tail)
    # Nothing applied, merged or deleted on either side.
    assert {p.name: p.read_bytes() for p in journal._segments(primary.data)} == before
    assert "t1" in ids(primary) and "t1" not in ids(follower)
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=primary.data)
    assert [e for e in events if "set_aside" in str(e)]


def test_a_fork_that_does_not_match_is_not_called_exact(boxes):
    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain="0" * 64)["set_aside"]
    assert not aside["exact"] and "differ" in " ".join(aside["problems"])
    with primary.active(), pytest.raises(replication.PromotionRefused) as refused:
        replication.rejoin(primary.data, NEW_URL)
    assert refused.value.code == "set_aside_not_exact"


def test_a_lower_or_equal_epoch_does_not_fence(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    with primary.active():
        for epoch in (1,):
            with pytest.raises((replication.PromotionRefused, ValueError)):
                replication.fence(primary.data, epoch=epoch, primary=NEW_URL, started_after_seq=0)
    assert journal.read_state(primary.data)["role"] == "primary"


def test_a_fenced_box_refuses_every_write_path(boxes, tmp_path, monkeypatch):
    """Records, objects, imports, packages, tokens, restore: every path of
    section 2 that changes a replicated file. Nothing on disk changes."""
    primary, follower = boxes
    with primary.active():
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
    write_event(primary, "e1")
    archive = tmp_path / "before.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=tmp_path / "objects",
                                        data_dir=primary.data)
    failover(primary, follower)
    fence_from(primary, follower)
    monkeypatch.setenv(object_server.PACKAGE_RESTORE_ENABLED_ENV, "true")
    before = files_of(primary)
    tokens = object_device_tokens.device_tokens_path(primary.data).read_bytes()
    head = journal.head_seq(primary.data)
    for method, path, body in [
        ("POST", "/admin/collections/notes/records", {"id": "x", "title": "t"}),
        ("PUT", "/admin/collections/notes/records/a1", {"title": "t2"}),
        ("DELETE", "/admin/collections/notes/records/a1", None),
        ("POST", "/admin/collections/events/records", {"id": "e", "what": "w"}),
        ("GET", "/objects/probe_writer", None),
        ("POST", "/packages/anything/restore", {"restore_point": "x"}),
        ("POST", "/admin/device-tokens", {"name": "c.example.net"}),
        ("DELETE", "/admin/device-tokens/a.example.net", None),
    ]:
        status, _h, payload = primary.call(method, path, body)
        assert status == 409, (method, path, status, payload)
        assert payload.get("primary") == NEW_URL, (method, path, payload)
    with primary.active():
        for attempt in (
            lambda: object_records.create_collection_record("notes", {"id": "y"},
                                                            base_dir=primary.data),
            lambda: object_records.prune_collection_records("events", keep_newer_than="2099",
                                                            base_dir=primary.data),
            lambda: object_device_tokens.revoke_where(lambda row: True, base_dir=primary.data),
            lambda: _import_rows(primary, tmp_path),
            lambda: _install_seed(primary, tmp_path),
        ):
            with pytest.raises(journal.NotPrimaryError):
                attempt()
        with pytest.raises(object_backup.BackupRestoreError):
            object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects",
                                                 data_dir=primary.data, overwrite=True,
                                                 prune_extra=True)
    assert files_of(primary) == before
    assert object_device_tokens.device_tokens_path(primary.data).read_bytes() == tokens
    assert journal.head_seq(primary.data) == head
    # Not replicated: still taken.
    assert primary.call("POST", "/admin/collections/plain/records", {"id": "p"})[0] == 201


def _import_rows(box, tmp_path):
    import object_import

    work = tmp_path / "import"
    work.mkdir(exist_ok=True)
    (work / "rows.json").write_text(json.dumps([{"id": "imp", "title": "x"}]))
    (work / "run.json").write_text(json.dumps({
        "order": ["notes"],
        "collections": {"notes": {"input": "rows.json", "mapping": {"id": "id", "title": "title"}}},
    }))
    reports = object_import.run_import(object_import.load_plan(work / "run.json"),
                                       base_dir=box.data, dry_run=False, actor="t",
                                       update_existing=True)
    errors = [str(getattr(report, "errors", "")) for report in reports]
    if any("NotPrimaryError" in error or "not the primary" in error or "fenced" in error
           for error in errors):
        raise journal.NotPrimaryError("refused")
    raise AssertionError(f"the import was not refused: {errors}")


def _install_seed(box, tmp_path):
    """The real install path, a seed into a replicated collection: refused
    before anything is written (the caller checks the files)."""
    root = tmp_path / "pkgs"
    package = root / "seeder"
    (package / "seed").mkdir(parents=True, exist_ok=True)
    (package / "seed" / "notes.tsv").write_text("id\ttitle\nseeded\tfrom a package\n")
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "seeder", "name": "Seeder", "version": "0.1.0", "objects": [], "schemas": [],
        "permissions": [], "migrations": [], "dependencies": [],
        "seed": [{"collection": "notes", "path": "seed/notes.tsv"}]}))
    try:
        object_packages.install_package("seeder", root=root, base_dir=box.data,
                                        object_roots=[Path(os.environ["DBBASIC_OBJECTS_DIR"])])
    except object_packages.PackageInstallError as exc:
        assert "fenced" in str(exc)
        raise journal.NotPrimaryError(str(exc)) from exc
    raise AssertionError("the install was not refused on a fenced box")


def test_a_fenced_box_refuses_device_tokens(boxes):
    """Its copy of the store no longer learns of revocations made on the
    new primary: no token authenticates here."""
    primary, follower = boxes
    with primary.active():
        _row, raw, _old = object_device_tokens.issue_token("p.example.net", "u1",
                                                           base_dir=primary.data)
    failover(primary, follower)
    fence_from(primary, follower)
    status, _h, payload = primary.call("GET", "/objects/probe_reader",
                                       headers=[("authorization", f"Bearer {raw}")])
    assert status == 503


def test_fencing_again_changes_nothing(boxes):
    primary, follower = boxes
    failover(primary, follower)
    first = fence_from(primary, follower)
    again = fence_from(primary, follower)
    assert not again["changed"] and again["set_aside"] == first["set_aside"]


def test_a_crash_before_the_set_aside_is_finished_later(boxes, monkeypatch):
    primary, follower = boxes
    tail = failover(primary, follower)
    with monkeypatch.context() as patched:
        patched.setattr(replication, "complete_set_aside",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            fence_from(primary, follower)
    state = journal.read_state(primary.data)
    assert state["role"] == "fenced" and state["set_aside"] == {"pending": True}
    assert primary.call("POST", "/admin/collections/notes/records", {"id": "x"})[0] == 409
    # The held daemon finishes it.
    with primary.active():
        object_daemon.run_passes(primary.data, object(), object_daemon.DaemonLoop())
    aside = journal.read_state(primary.data)["set_aside"]
    assert aside["count"] == len(tail) and aside["exact"]


# --- an inbound higher epoch, and the peer probe --------------------------------------------------


def test_an_inbound_higher_epoch_does_not_fence(boxes, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    asked = []
    monkeypatch.setattr(replication, "probe_peers", lambda base_dir, **k: asked.append(1) or {})
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    status, _h, payload = primary.call(
        "GET", "/replication/changes", headers=[("authorization", f"Bearer {follower.key}")],
        query="after=0&epoch=9&chain=")
    assert status == 410 and payload["error"] == "cursor_gone"
    assert journal.read_state(primary.data)["role"] == "primary"
    write_note(primary, "still")  # still takes writes
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=primary.data)
    assert [e for e in events if "higher_epoch_seen" in str(e)]
    for _ in range(50):
        if asked:
            break
        time.sleep(0.02)
    assert asked  # a probe was asked for; it alone may fence


def _peer_answer(payload):
    return lambda peer: replication.Answer(200, {}, json.dumps(payload).encode())


def test_a_peer_that_is_primary_of_a_higher_epoch_fences(boxes, monkeypatch):
    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    with primary.active():
        result = replication.probe_peers(primary.data, transport=_peer_answer(status))
    assert result["fenced"]
    state = journal.read_state(primary.data)
    assert state["role"] == "fenced" and state["fenced_by"]["how"] == "peer_probe"
    assert state["set_aside"]["exact"] and state["set_aside"]["count"] == 3


@pytest.mark.parametrize("answer", [
    {"status": "ok", "role": "primary", "epoch": 1, "epoch_started_after_seq": 0},
    {"status": "ok", "role": "follower", "epoch": 5},
    {"status": "ok", "role": "fenced", "epoch": 5},
])
def test_a_peer_that_is_not_a_higher_primary_does_not_fence(boxes, monkeypatch, answer):
    primary, follower = boxes
    write_note(primary, "n1")
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    with primary.active():
        assert not replication.probe_peers(primary.data, transport=_peer_answer(answer))["fenced"]
    assert journal.read_state(primary.data)["role"] == "primary"


def test_an_unreachable_peer_does_not_fence(boxes, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))

    def down(peer):
        raise replication.Unreachable("connection refused")

    with primary.active():
        result = replication.probe_peers(primary.data, transport=down)
    assert not result["fenced"] and journal.read_state(primary.data)["role"] == "primary"


def test_the_daemon_probes_before_its_first_reaction(boxes, monkeypatch):
    from test_replication_daemon import _spy_on_every_pass

    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    real = replication.probe_peers
    monkeypatch.setattr(replication, "probe_peers",
                        lambda base_dir, **k: real(base_dir, transport=_peer_answer(status)))
    calls = _spy_on_every_pass(monkeypatch)
    with primary.active():
        object_daemon.run_passes(primary.data, object(), object_daemon.DaemonLoop())
    assert calls == ["_beat", "cleanup_ratelimit"]
    assert journal.read_state(primary.data)["role"] == "fenced"


# --- rejoin ----------------------------------------------------------------------------------


def test_rejoin_retires_the_journal_and_the_next_pull_reseeds_to_the_new_primary(boxes, tmp_path):
    primary, follower = boxes
    failover(primary, follower)
    write_note(follower, "on-new")
    fence_from(primary, follower)
    segments = {p.name: p.read_bytes() for p in journal._segments(primary.data)}
    with primary.active():
        result = replication.rejoin(primary.data, NEW_URL)
    assert result["role"] == "follower" and any(NEW_URL in step for step in result["next_steps"])
    assert not journal._segments(primary.data)
    retired = list((journal.replication_dir(primary.data) / journal.RETIRED_DIR).iterdir())
    assert len(retired) == 1
    assert {p.name: p.read_bytes() for p in retired[0].glob("*.jsonl")} == segments
    assert list(replication.set_aside_dir(primary.data).glob("*.jsonl"))  # kept
    # The environment follows the new primary, with its key.
    primary.env.update({replication.FOLLOWER_OF_ENV: NEW_URL,
                        replication.FOLLOWER_KEY_FILE_ENV: str(tmp_path / "secrets" / "old.key")})
    give_key(follower, primary)
    with primary.active():
        assert object_server._check_replication_settings() is None
    assert pull(follower, primary)["state"] == "ok"
    assert ids(primary) == ids(follower) and "t1" not in ids(primary)
    assert journal.stream_digest(primary.data, "notes") == journal.stream_digest(follower.data,
                                                                                 "notes")


def test_a_crash_in_rejoin_is_finished_by_rejoin_again(boxes, monkeypatch):
    primary, follower = boxes
    failover(primary, follower)
    fence_from(primary, follower)
    real = os.replace

    def dying(source, target):
        if Path(source).name == journal.JOURNAL_DIR:
            raise OSError("killed")
        return real(source, target)

    with monkeypatch.context() as patched:
        patched.setattr(journal.os, "replace", dying)
        with primary.active(), pytest.raises(OSError):
            replication.rejoin(primary.data, NEW_URL)
    state = journal.read_state(primary.data)
    assert state["role"] == "follower" and state.get("retire_journal")
    primary.env.update({replication.FOLLOWER_OF_ENV: NEW_URL,
                        replication.FOLLOWER_KEY_FILE_ENV: "/nonexistent"})
    with primary.active():
        assert "did not finish" in object_server._check_replication_settings()
        replication.rejoin(primary.data, NEW_URL)
    assert not journal._segments(primary.data)
    assert not journal.read_state(primary.data).get("retire_journal")


def test_a_third_follower_repointed_gets_410_and_reseeds(boxes, tmp_path):
    """It pulled more of the old primary than the promoted box did; none of
    those old-epoch entries survives the switch."""
    primary, follower = boxes
    third = new_follower(tmp_path, "third", primary, url=PRIMARY_URL)
    caught_up(primary, follower, "a1")
    write_note(primary, "only-third")
    assert pull(primary, third)["state"] == "ok"
    promote(follower)
    as_primary(follower)
    write_note(follower, "b1")
    with third.active():
        replication.rejoin(third.data, NEW_URL)
    third.env[replication.FOLLOWER_OF_ENV] = NEW_URL
    give_key(follower, third)
    log: list = []
    result = pull(follower, third, transport=transport_to(follower, third.key, log))
    assert result["state"] == "ok" and result["reseeded"]
    assert log[0][0] == "changes" and log[1][0] == "snapshot"  # 410 first, then the reseed
    assert follower_state(third)["epoch"] == journal.read_state(follower.data)["epoch"]
    assert "only-third" not in ids(third) and ids(third) == ids(follower)


def test_rejoin_refuses_a_primary(boxes):
    primary, _follower = boxes
    write_note(primary, "n1")
    with primary.active(), pytest.raises(replication.PromotionRefused):
        replication.rejoin(primary.data, NEW_URL)


# --- S9: device tokens across the promotion -------------------------------------------------------


def test_revoked_and_rotated_out_tokens_stay_dead_after_promotion(boxes):
    primary, follower = boxes
    with primary.active():
        _r, rotated_out, _o = object_device_tokens.issue_token("home.example.net", "u1",
                                                               base_dir=primary.data)
        _r, active, _o = object_device_tokens.issue_token("home.example.net", "u1",
                                                          base_dir=primary.data)
        _r, revoked, _o = object_device_tokens.issue_token("office.example.net", "u1",
                                                           base_dir=primary.data)
        object_device_tokens.revoke_token("office.example.net", base_dir=primary.data)
    caught_up(primary, follower, "n1")
    promote(follower)
    as_primary(follower)

    def probe(raw):
        return follower.call("GET", "/objects/probe_reader",
                             headers=[("authorization", f"Bearer {raw}")])[0]

    assert probe(rotated_out) == 401
    assert probe(revoked) == 401
    assert probe(active) == 200
    # Live on the new primary: it revokes, and the revoke holds.
    with follower.active():
        object_device_tokens.revoke_token("home.example.net", base_dir=follower.data)
    assert probe(active) == 401


def test_a_revoke_in_the_old_primarys_tail_is_named_in_the_set_aside(boxes):
    """A revoke the follower never saw is NOT on the new primary: that token
    works there. The set-aside must say so loudly, by name."""
    primary, follower = boxes
    with primary.active():
        object_device_tokens.issue_token("lost.example.net", "u1", base_dir=primary.data)
    caught_up(primary, follower, "a1")
    with primary.active():
        object_device_tokens.revoke_token("lost.example.net", base_dir=primary.data)
    promote(follower)
    as_primary(follower)
    aside = fence_from(primary, follower)["set_aside"]
    assert aside["device_token_revocations"] == ["lost.example.net"]
    item = replication._fenced_attention_item(journal.read_state(primary.data))
    assert "device-token" in item["detail"]


# --- the admin routes -----------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/admin/replication/promote", "/admin/replication/fence",
                                  "/admin/replication/rejoin"])
def test_the_acts_are_post_only_admin_only_and_same_origin(boxes, path):
    primary, follower = boxes
    caught_up(primary, follower, "n1")
    assert follower.call("GET", path)[0] == 405
    assert follower.call("POST", path, {}, headers=[])[0] == 401
    status, _h, _p = follower.call("POST", path, {}, headers=auth_headers() + [
        ("origin", "https://evil.example"), ("host", "localhost")])
    assert status == 403
    assert journal.read_state(follower.data)["role"] == "follower"


def test_promote_fence_rejoin_over_http(boxes):
    primary, follower = boxes
    caught_up(primary, follower, "a1")
    write_note(primary, "t1")
    epoch = follower_state(follower)["epoch"]
    status, _h, refused = follower.call("POST", "/admin/replication/promote",
                                        {"expected_epoch": epoch})
    assert status == 409 and refused["code"] == "confirmation_required"
    status, _h, promoted = follower.call("POST", "/admin/replication/promote",
                                         {"expected_epoch": epoch, "primary_is_stopped": True})
    assert status == 200 and promoted["epoch"] == epoch + 1
    as_primary(follower)
    status, _h, payload = follower.call("GET", "/replication/status")
    assert payload["epoch_chain"] == promoted["chain"]
    status, _h, fenced = primary.call("POST", "/admin/replication/fence", {
        "epoch": payload["epoch"], "primary": NEW_URL,
        "started_after_seq": payload["epoch_started_after_seq"], "chain": payload["epoch_chain"],
        "floors": payload["epoch_floors"]})
    assert status == 200 and fenced["set_aside"]["count"] == 1
    status, _h, payload = primary.call("GET", "/replication/status")
    assert payload["role"] == "fenced" and payload["set_aside"]["count"] == 1
    status, _h, again = primary.call("POST", "/admin/replication/fence", {
        "epoch": 1, "primary": NEW_URL, "started_after_seq": 0})
    assert status == 400 or (status == 200 and not again["changed"])
    status, _h, rejoined = primary.call("POST", "/admin/replication/rejoin",
                                        {"primary": NEW_URL})
    assert status == 202 and rejoined["role"] == "follower"


def test_a_rejoined_box_follows_only_the_primary_it_was_rejoined_to(boxes, tmp_path):
    """A daemon still running with the old setting must not pull from the
    old primary (with the new key, or taking its entries), nor quietly undo
    the rejoin; a start with the old setting is refused, naming the new."""
    primary, follower = boxes
    third = new_follower(tmp_path, "third", primary, url=PRIMARY_URL)
    caught_up(primary, follower, "a1")
    assert pull(primary, third)["state"] == "ok"
    promote(follower)
    as_primary(follower)
    with third.active():
        replication.rejoin(third.data, NEW_URL)
    write_note(primary, "old-epoch")  # the old box, still up somewhere
    log: list = []
    result = pull(primary, third, transport=transport_to(primary, third.key, log))
    assert result["state"] == replication.STATE_MISCONFIGURED and log == []
    assert journal.read_state(third.data)["primary"] == NEW_URL
    assert "old-epoch" not in ids(third)
    with third.active():
        refusal = object_server._check_replication_settings()
    assert refusal and f"{replication.FOLLOWER_OF_ENV}={NEW_URL}" in refusal
    third.env[replication.FOLLOWER_OF_ENV] = NEW_URL
    give_key(follower, third)
    assert pull(follower, third)["state"] == "ok"
    assert "rejoined_to" not in journal.read_state(third.data)
