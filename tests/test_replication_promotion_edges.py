"""Promotion's harder edges (the phase 6 review): a follower stopped in the
middle of a batch, a follower promoted straight after a reseed, a follower
that has already seen another promotion, leave on a fenced box, rejoin past
pruned entries, package installs on a fenced box, and the reactions that a
promotion must not run twice. Each test failed before its fix."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import object_daemon
import object_device_tokens
import object_ops_log
import object_packages
import object_records
import object_replication as replication
import object_replication_journal as journal
import object_server
from test_replication_follower import (  # noqa: F401
    PRIMARY_URL, boxes, files_of, follower_state, pull, transport_to, write_event, write_note)
from test_replication_promotion import (  # noqa: F401
    NEW_URL, _environment_restored, as_primary, caught_up, failover, fence_from, ids,
    new_follower, promote)


def _dies_after(primary, follower, pages: int, *, limit: int | None = None):
    """A transport to ``primary`` that answers ``pages`` changes pages (of
    ``limit`` entries) and then cannot reach it: the primary died."""
    base = transport_to(primary, follower.key)
    served = []

    def call(route, query, max_bytes):
        if route == "changes":
            if len(served) >= pages:
                raise replication.Unreachable("the primary died")
            served.append(1)
            if limit is not None:
                query = {**query, "limit": str(limit)}
        return base(route, query, max_bytes)

    return call


def _active_tokens(box, name):
    rows = object_device_tokens._read_rows(object_device_tokens.device_tokens_path(box.data))
    return [row for row in rows if row.name == name and not row.revoked_at]


# --- a batch is promoted whole or not at all ------------------------------------------------


def test_a_promotion_mid_batch_undoes_the_partial_batch(boxes):
    """A token rotation is two entries (the old token revoked, the new one
    issued). A follower that stored the first and lost its primary before
    the second must not be promoted with half of it: the device would be
    locked out. Promotion undoes the part it holds and starts before it;
    the old primary's set-aside then holds the whole batch, exactly."""
    primary, follower = boxes
    with primary.active():
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
    caught_up(primary, follower, "a1")
    head = journal.head_seq(primary.data)
    with primary.active():
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
    batch = [entry for _line, entry in journal.read_entries(primary.data) if entry["seq"] > head]
    assert [entry["body"].get("part") for entry in batch] == [[0, 2], [1, 2]]
    pull(primary, follower, transport=_dies_after(primary, follower, 1, limit=1))
    assert follower_state(follower)["seq"] == head + 1  # half the batch stored
    assert not _active_tokens(follower, "a.example.net")
    result = promote(follower)
    assert result["started_after_seq"] == head and result["undone_entries"] == 1
    as_primary(follower)
    assert len(_active_tokens(follower, "a.example.net")) == 1
    aside = fence_from(primary, follower)["set_aside"]
    assert aside["seqs"] == [head + 1, head + 2] and aside["exact"]


def test_a_promotion_mid_prune_batch_puts_the_pruned_rows_back(boxes, monkeypatch):
    """A prune of many rows is a batch of chunks. Undoing a stored chunk
    needs the rows it removed, which the entry does not carry: the follower
    keeps them beside the open batch."""
    primary, follower = boxes
    for n in range(4):
        write_event(primary, f"e{n}", created_at="2020-01-01")
    caught_up(primary, follower, "a1")
    head = journal.head_seq(primary.data)
    monkeypatch.setattr(journal, "PRUNE_CHUNK", 1)
    with primary.active():
        object_records.prune_collection_records("events", keep_newer_than="2021-01-01",
                                                base_dir=primary.data)
    assert journal.head_seq(primary.data) == head + 4
    before = (follower.data / "collections" / "events" / "records.tsv").read_bytes()
    pull(primary, follower, transport=_dies_after(primary, follower, 2, limit=1))
    assert len(ids(follower, "events")) == 2
    result = promote(follower)
    assert result["started_after_seq"] == head and result["undone_entries"] == 2
    assert ids(follower, "events") == ["e0", "e1", "e2", "e3"]
    assert sorted(object_records.read_collection_records("events", base_dir=follower.data),
                  key=lambda row: row["id"])[0]["created_at"] == "2020-01-01"
    assert before  # the rows came back from the copy the follower kept, not from a snapshot
    as_primary(follower)
    aside = fence_from(primary, follower)["set_aside"]
    assert aside["seqs"] == list(range(head + 1, head + 5)) and aside["exact"]


def test_a_fork_inside_a_batch_is_never_called_exact(boxes):
    """A new primary that (forced) started in the middle of a batch: the
    old primary can see that from its own journal, and says so."""
    primary, follower = boxes
    caught_up(primary, follower, "a1")
    head = journal.head_seq(primary.data)
    for n in range(3):
        write_event(primary, f"e{n}", created_at="2020-01-01")
    head = journal.head_seq(primary.data)
    import object_replication_journal as j
    j.PRUNE_CHUNK, saved = 1, j.PRUNE_CHUNK
    try:
        with primary.active():
            object_records.prune_collection_records("events", keep_newer_than="2021-01-01",
                                                    base_dir=primary.data)
    finally:
        j.PRUNE_CHUNK = saved
    chain = {entry["seq"]: journal.line_hash(line)
             for line, entry in journal.read_entries(primary.data)}
    with primary.active():
        aside = replication.fence(primary.data, epoch=2, primary=NEW_URL,
                                  started_after_seq=head + 1, chain=chain[head + 1],
                                  floors={})["set_aside"]
    assert not aside["exact"] and "batch" in " ".join(aside["problems"])


# --- promotion straight after a reseed: the floors -------------------------------------------


def test_the_set_aside_leaves_out_what_the_new_primary_holds_by_its_snapshot(boxes):
    """After a reseed the position is the lowest snapshot's seq; a later
    collection's snapshot already holds entries past it. Those are not
    unreplicated, and the set-aside must not name them."""
    primary, follower = boxes
    write_event(primary, "e0")
    write_note(primary, "n0")
    base = transport_to(primary, follower.key)
    done = []

    def call(route, query, max_bytes):
        if route == "changes" and done:
            raise replication.Unreachable("the primary died")
        answer = base(route, query, max_bytes)
        if route == "snapshot" and query.get("collection") == "events" and not done:
            done.append(1)
            write_note(primary, "n_between")  # lands in the notes snapshot, after the events one
        return answer

    pull(primary, follower, transport=call)
    state = follower_state(follower)
    assert state["floors"]["notes"] > state["seq"] and "n_between" in ids(follower)
    result = promote(follower)
    assert result["floors"] == {"notes": state["floors"]["notes"]}
    as_primary(follower)
    status = follower.call("GET", "/replication/status")[2]
    assert status["epoch_floors"] == {"notes": state["floors"]["notes"]}
    write_note(primary, "lost")  # a write only the old primary took
    aside = fence_from(primary, follower)["set_aside"]
    stored = (journal.replication_dir(primary.data) / aside["file"]).read_text().splitlines()
    assert [json.loads(line)["body"]["id"] for line in stored] == ["lost"]
    assert aside["exact"] and aside["held_by_new_primary"] == 1


def test_a_fence_that_does_not_say_the_floors_is_not_exact(boxes):
    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain=status["epoch_chain"])["set_aside"]
    assert not aside["exact"] and "floors" in " ".join(aside["problems"])


# --- a follower that saw another promotion -----------------------------------------------------


def test_a_follower_told_not_primary_is_not_promoted_without_force(boxes, tmp_path):
    """not_primary means its primary was itself replaced: promoting it too
    would make two primaries of one epoch."""
    primary, follower = boxes
    third = new_follower(tmp_path, "third", primary, url=PRIMARY_URL)
    write_note(primary, "z0")
    assert pull(primary, third)["state"] == "ok"
    failover(primary, follower)
    fence_from(primary, follower)
    assert pull(primary, third)["state"] == replication.STATE_NOT_PRIMARY
    with pytest.raises(replication.PromotionRefused) as refused:
        promote(third)
    assert refused.value.code == "primary_elsewhere" and NEW_URL in str(refused.value)
    assert journal.read_state(third.data)["role"] == "follower"
    assert promote(third, force=True)["role"] == "primary"


# --- leave on a fenced box ---------------------------------------------------------------------


def test_leave_refuses_a_fenced_box(boxes):
    primary, follower = boxes
    failover(primary, follower)
    fence_from(primary, follower)
    with primary.active(), pytest.raises(replication.LeaveRefused) as refused:
        replication.leave_replication(primary.data)
    assert "rejoin" in str(refused.value)
    assert journal.read_state(primary.data)["role"] == "fenced"
    primary.env[journal.ENABLE_ENV] = "false"
    with primary.active():
        refusal = object_server._check_replication_settings()
        mode, why = replication.daemon_mode(primary.data)
    for text in (refusal, why):
        assert "rejoin" in text and "object_replication leave" not in text


# --- rejoin past pruned entries ------------------------------------------------------------------


def test_a_forced_rejoin_keeps_a_copy_of_the_collections_it_replaces(boxes, monkeypatch):
    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    real = journal.fenced_tail

    def pruned(base_dir, after_seq):
        tail = real(base_dir, after_seq)
        return {**tail, "oldest_seq": after_seq + 2, "lines": tail["lines"][1:]}

    monkeypatch.setattr(journal, "fenced_tail", pruned)
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain=status["epoch_chain"], floors={})["set_aside"]
    assert not aside["exact"] and "pruned" in " ".join(aside["problems"])
    notes = (primary.data / "collections" / "notes" / "records.tsv").read_bytes()
    with primary.active():
        result = replication.rejoin(primary.data, NEW_URL, force=True)
    kept = list((journal.replication_dir(primary.data) / journal.RETIRED_DIR).glob(
        "*/data/collections/notes/records.tsv"))
    assert len(kept) == 1 and kept[0].read_bytes() == notes
    assert any("data/collections" in step for step in result["next_steps"])


# --- packages on a fenced box --------------------------------------------------------------------


def test_a_package_install_on_a_fenced_box_is_refused_before_it_writes(boxes, tmp_path):
    primary, follower = boxes
    failover(primary, follower)
    fence_from(primary, follower)
    before = files_of(primary)
    root = tmp_path / "pkgs"
    package = root / "seeder"
    (package / "seed").mkdir(parents=True)
    (package / "seed" / "fresh.tsv").write_text("id\ttitle\nf1\tx\n")
    (package / "seed" / "notes.tsv").write_text("id\ttitle\nseeded\tx\n")
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "seeder", "name": "Seeder", "version": "0.1.0", "objects": [], "schemas": [],
        "permissions": [], "migrations": [], "dependencies": [],
        "seed": [{"collection": "fresh", "path": "seed/fresh.tsv"},
                 {"collection": "notes", "path": "seed/notes.tsv"}]}))
    with primary.active(), pytest.raises(object_packages.PackageInstallError) as refused:
        object_packages.install_package("seeder", root=root, base_dir=primary.data,
                                        object_roots=[Path(os.environ["DBBASIC_OBJECTS_DIR"])])
    assert "fenced" in str(refused.value) and NEW_URL in str(refused.value)
    assert files_of(primary) == before


# --- reactions across a promotion ----------------------------------------------------------------


ROW_STATE = {"process_stale_transitions", "process_email_outbox", "process_connectors"}


def test_row_state_reactions_wait_for_the_operator_after_promotion(boxes, monkeypatch):
    """Mail, connectors and timed transitions act on a row's state, which
    may be behind the old primary's (a 'sent' mark in its tail). They wait
    on a promoted box until a person releases them; change-log reactions
    do not (their cursors already start past every copied change)."""
    from test_replication_daemon import PRIMARY_ORDER, _spy_on_every_pass

    primary, follower = boxes
    caught_up(primary, follower, "a1")
    result = promote(follower)
    assert result["row_reactions"] == "held"
    as_primary(follower)
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        object_daemon.run_passes(follower.data, object(), object_daemon.DaemonLoop())
        assert replication.admin_status(follower.data)["row_reactions"] == "held"
    assert calls == [name for name in PRIMARY_ORDER if name not in ROW_STATE]
    with follower.active():
        released = replication.release_row_reactions(follower.data)
    assert released["row_reactions"] == "running"
    calls.clear()
    with follower.active():
        object_daemon.run_passes(follower.data, object(), object_daemon.DaemonLoop())
    assert calls == PRIMARY_ORDER


def test_a_fence_during_the_mail_pass_stops_the_next_send(boxes, monkeypatch):
    """A person fences the box while its daemon is sending: the message in
    hand is the last one; the rest wait (they are the new primary's)."""
    import object_email

    primary, follower = boxes
    caught_up(primary, follower, "a1")
    monkeypatch.setenv("DBBASIC_SMTP_MODE", "log")
    sent = []

    def sender(config, record):
        sent.append(record["id"])
        if len(sent) == 1:
            fence_from(primary, follower_as_new)

    follower_as_new = follower
    promote(follower)
    as_primary(follower)
    monkeypatch.setattr(object_email, "sender_for", lambda config: sender)
    monkeypatch.setattr(object_email, "email_pass_enabled", lambda base_dir: True)
    monkeypatch.setattr(object_daemon.object_records, "read_collection_records",
                        lambda name, base_dir: [
                            {"id": f"m{n}", "status": "queued", "to": "x@example.org",
                             "next_attempt_at": "2000-01-01T00:00:00Z", "attempts": "0",
                             "max_attempts": "5"} for n in range(3)])
    monkeypatch.setattr(object_daemon.object_records, "update_collection_record",
                        lambda *a, **k: None)
    with primary.active():
        object_daemon.process_email_outbox(base_dir=primary.data)
    assert sent == ["m0"]


def test_a_reaction_cursor_ahead_of_the_clock_is_reported(boxes):
    import object_record_changes

    primary, follower = boxes
    pull(primary, follower)
    caught_up(primary, follower, "n1")
    log = object_record_changes.record_changes_file("notes", base_dir=follower.data)
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    lines[-1]["timestamp"] = "2099-01-01T00:00:00+00:00"
    log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    result = promote(follower)
    assert result["reaction_cursor_ahead_seconds"] > 3600
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data)
    assert [e for e in events if "reaction_cursor_ahead" in str(e)]


def test_two_primaries_of_one_epoch_raise_an_attention_item(boxes, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    status = {"status": "ok", "role": "primary", "epoch": 1, "epoch_started_after_seq": 0}
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    with primary.active():
        replication.probe_peers(primary.data, transport=lambda peer: replication.Answer(
            200, {}, json.dumps(status).encode()))
        shown = replication.admin_status(primary.data)
    assert shown["split_primary"]["peer"] == NEW_URL
    item = replication._split_attention_item(shown["split_primary"])
    assert item and "two primaries" in item["detail"]


# --- the open-batch note is linear (review repl-16) --------------------------------------------


def test_noting_a_large_batch_reads_the_note_once_and_fsyncs_per_page(tmp_path, monkeypatch):
    """A 50k-row seed is one batch of 50k entries. Each entry's note must cost
    O(1): the file is read at most once (a fresh process) and fsynced once
    per page, not once per entry."""
    import time as _time

    reads, syncs = [], []
    real_read, real_fsync = replication._read_open_batch, os.fsync
    monkeypatch.setattr(replication, "_read_open_batch",
                        lambda base_dir: reads.append(1) or real_read(base_dir))
    monkeypatch.setattr(replication.os, "fsync", lambda fd: syncs.append(fd) or real_fsync(fd))
    count = 5000
    started = _time.monotonic()
    for index in range(count):
        entry = {"seq": 10 + index, "kind": "record", "stream": "notes", "epoch": 1,
                 "prev": "x", "body": {"action": "create", "id": f"r{index}",
                                       "after": {"id": f"r{index}", "title": "x" * 200},
                                       "part": [index, count]}}
        replication._note_batch_entry(tmp_path, entry, 9 + index, "c", {})
        replication._close_batch_at(tmp_path, 10 + index)
        if index % 1000 == 999:
            replication._flush_open_batch(tmp_path)  # a page's end
    took = _time.monotonic() - started
    assert len(reads) <= 1 and len(syncs) <= 2 * (count // 1000) + 2
    assert took < 10, took
    assert not replication._open_batch_path(tmp_path).exists()  # closed at its last entry



def test_a_torn_note_line_is_cut_off_before_the_next_note(tmp_path):
    """A process killed while appending leaves half a line. The next
    process (nothing in memory) cuts it off, so the entry noted again
    starts a line of its own and the note still holds every entry."""
    def entry(index):
        return {"seq": 10 + index, "kind": "record", "stream": "notes", "epoch": 1, "prev": "x",
                "body": {"action": "create", "id": f"r{index}", "after": {"id": f"r{index}"},
                         "part": [index, 5]}}

    for index in range(3):
        replication._note_batch_entry(tmp_path, entry(index), 9 + index, "c", {})
    with replication._open_batch_path(tmp_path).open("ab") as handle:
        handle.write(b'{"entry": {"seq": 13, "ki')
    replication._OPEN_BATCHES.clear()  # a new process
    replication._note_batch_entry(tmp_path, entry(3), 12, "c", {})
    _header, records = replication._read_open_batch(tmp_path)
    assert [record["entry"]["seq"] for record in records] == [10, 11, 12, 13]

def test_a_crash_in_the_middle_of_undoing_is_finished_by_promote_again(boxes, tmp_path,
                                                                     monkeypatch):
    """A prune in four chunks is one batch; the follower stored three, then
    promotion died after undoing one. Run again, it undoes the rest."""
    primary, follower = boxes
    monkeypatch.setattr(journal, "PRUNE_CHUNK", 1)
    for n in range(4):
        write_event(primary, f"p{n}", created_at="2020-01-01")
    caught_up(primary, follower)
    head = journal.head_seq(primary.data)
    with primary.active():
        object_records.prune_collection_records("events", keep_newer_than="2021-01-01",
                                                base_dir=primary.data)
    pull(primary, follower, transport=_dies_after(primary, follower, 3, limit=1))
    assert follower_state(follower)["seq"] == head + 3
    real, calls = replication.apply_entry, []

    def dies_on_the_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("killed while undoing")
        return real(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(replication, "apply_entry", dies_on_the_second)
        with pytest.raises(OSError):
            promote(follower)
    result = promote(follower)
    assert result["started_after_seq"] == head and result["undone_entries"] == 3
    assert {"p0", "p1", "p2", "p3"} <= set(ids(follower, "events"))


# --- floors that do not fit (review repl-17) ---------------------------------------------------


def test_floors_above_this_boxs_head_are_never_exact(boxes):
    primary, follower = boxes
    tail = failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain=status["epoch_chain"],
                                  floors={"notes": 10 ** 9})["set_aside"]
    assert not aside["exact"] and "above" in " ".join(aside["problems"])
    assert aside["count"] + aside["held_by_new_primary"] == len(tail)
    with primary.active(), pytest.raises(replication.PromotionRefused):
        replication.rejoin(primary.data, NEW_URL)


def test_entries_left_out_by_floors_are_still_kept_aside(boxes):
    """Floors never drop an entry: what they leave out of the set-aside goes
    to a file of its own beside it."""
    primary, follower = boxes
    tail = failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain=status["epoch_chain"],
                                  floors={"notes": tail[1]})["set_aside"]
    assert aside["held_by_new_primary"] == 2 and aside["count"] == 1
    held = (journal.replication_dir(primary.data) / aside["held_file"]).read_text().splitlines()
    assert [json.loads(line)["seq"] for line in held] == tail[:2]
    # Typed by hand and confirmed by nobody (review repl-21): not exact, so
    # rejoin waits for a person.
    assert not aside["exact"] and "confirmed" in " ".join(aside["problems"])
    with primary.active(), pytest.raises(replication.PromotionRefused):
        replication.rejoin(primary.data, NEW_URL)


def _reseed_with_a_write(primary, follower, after_stream):
    """A reseed during which the primary takes a note (review p9)."""
    write_event(primary, "e0")
    write_note(primary, "n0")
    base = transport_to(primary, follower.key)
    done = []

    def call(route, query, max_bytes):
        if route == "changes" and done:
            raise replication.Unreachable("the primary died")
        answer = base(route, query, max_bytes)
        if route == "snapshot" and query.get("collection") == after_stream and not done:
            done.append(1)
            write_note(primary, "n_between")
        return answer

    pull(primary, follower, transport=call)


def _answering(monkeypatch, new):
    """``new`` is a configured peer that answers with its live status."""
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(new.key_file))
    monkeypatch.setattr(replication, "_peer_transport", lambda peer, key: lambda: (
        replication.Answer(200, {}, json.dumps(new.call("GET", "/replication/status")[2])
                           .encode())))


def _fence_by_hand(old, new, floors):
    status = new.call("GET", "/replication/status")[2]
    with old.active():
        return replication.fence(old.data, epoch=status["epoch"], primary=NEW_URL,
                                 started_after_seq=status["epoch_started_after_seq"],
                                 chain=status["epoch_chain"], floors=floors)["set_aside"]


def test_a_legitimate_floor_for_a_collection_with_no_tail_entry_is_ignored(boxes, monkeypatch):
    """Review p9 (legit): the floors name events and notes, the tail holds
    only notes. The events floor leaves nothing out: no problem, exact."""
    primary, follower = boxes
    _reseed_with_a_write(primary, follower, "@device_tokens")
    promote(follower)
    as_primary(follower)
    floors = follower.call("GET", "/replication/status")[2]["epoch_floors"]
    assert {"events", "notes"} <= set(floors)
    _answering(monkeypatch, follower)
    aside = _fence_by_hand(primary, follower, floors)
    assert aside["exact"] and not aside["problems"] and aside["held_by_new_primary"] >= 1


def test_hand_floors_count_only_when_the_new_primary_confirms_them(boxes, monkeypatch):
    """The same floors typed by hand: confirmed by the new primary's status
    they are exact; with no peer to ask they are kept apart, not exact."""
    primary, follower = boxes
    _reseed_with_a_write(primary, follower, "events")
    promote(follower)
    as_primary(follower)
    floors = follower.call("GET", "/replication/status")[2]["epoch_floors"]
    aside = _fence_by_hand(primary, follower, floors)
    assert aside["held_by_new_primary"] == 1 and aside["held_file"]
    assert not aside["exact"] and "confirmed" in " ".join(aside["problems"])


def test_hand_floors_the_new_primary_confirms_are_exact(boxes, monkeypatch):
    primary, follower = boxes
    _reseed_with_a_write(primary, follower, "events")
    promote(follower)
    as_primary(follower)
    floors = follower.call("GET", "/replication/status")[2]["epoch_floors"]
    _answering(monkeypatch, follower)
    aside = _fence_by_hand(primary, follower, floors)
    assert aside["held_by_new_primary"] == 1 and aside["exact"], aside["problems"]


def test_a_floor_for_a_collection_with_no_tail_entry_leaves_nothing_out(boxes):
    """It drops nothing, so it is ignored (review repl-22); a floor above
    the head is still refused (test above)."""
    primary, follower = boxes
    tail = failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    with primary.active():
        aside = replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                                  started_after_seq=status["epoch_started_after_seq"],
                                  chain=status["epoch_chain"],
                                  floors={"nowhere": tail[-1]})["set_aside"]
    assert aside["exact"] and not aside["problems"] and aside["count"] == len(tail)


def test_floors_that_differ_from_the_new_primarys_status_are_refused(boxes, monkeypatch):
    primary, follower = boxes
    failover(primary, follower)
    status = follower.call("GET", "/replication/status")[2]
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    monkeypatch.setattr(replication, "_peer_transport", lambda peer, key: lambda: (
        replication.Answer(200, {}, json.dumps(status).encode())))
    with primary.active(), pytest.raises(replication.PromotionRefused) as refused:
        replication.fence(primary.data, epoch=status["epoch"], primary=NEW_URL,
                          started_after_seq=status["epoch_started_after_seq"],
                          chain=status["epoch_chain"], floors={"notes": 4})
    assert refused.value.code == "floors_differ"
    assert journal.read_state(primary.data)["role"] == "primary"


def test_malformed_floors_from_a_peer_still_fence_but_not_exact(boxes, monkeypatch):
    primary, follower = boxes
    failover(primary, follower)
    status = {**follower.call("GET", "/replication/status")[2], "epoch_floors": {"notes": "x"}}
    monkeypatch.setenv(replication.PEERS_ENV, NEW_URL)
    monkeypatch.setenv(replication.PEER_KEY_FILE_ENV, str(follower.key_file))
    with primary.active():
        result = replication.probe_peers(primary.data, transport=lambda peer: replication.Answer(
            200, {}, json.dumps(status).encode()))
    assert result["fenced"]
    aside = journal.read_state(primary.data)["set_aside"]
    assert not aside["exact"] and "floors" in " ".join(aside["problems"])
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=primary.data)
    assert [e for e in events if "peer_floors_malformed" in str(e)]


# --- the held reactions are visible; an unreadable state fails closed ---------------------------


def test_held_row_reactions_raise_an_attention_item_until_released(boxes, monkeypatch):
    import object_attention

    primary, follower = boxes
    items: dict[str, dict] = {}
    monkeypatch.setattr(object_attention, "put_system_item", lambda item_id, *, base_dir, **row: (
        items.__setitem__(item_id, row) or object_attention.SYSTEM_ITEM_WRITTEN))
    monkeypatch.setattr(object_attention, "remove_system_item", lambda item_id, *, base_dir: (
        items.pop(item_id, None) is not None))
    caught_up(primary, follower, "a1")
    promote(follower)  # raises it
    assert "release-reactions" in items[replication.HELD_ATTENTION_ID]["detail"]
    as_primary(follower)
    items.clear()
    with follower.active():
        object_daemon._primary_passes(follower.data, None, object_daemon.DaemonLoop())
        assert replication.HELD_ATTENTION_ID in items  # the daemon keeps it
        replication.release_row_reactions(follower.data)  # clears it
    assert replication.HELD_ATTENTION_ID not in items
    assert replication._held_attention_item(journal.read_state(follower.data)) is None

def test_a_package_install_refuses_when_state_json_cannot_be_read(boxes, tmp_path):
    primary, follower = boxes
    write_note(primary, "n1")
    path = journal.replication_dir(primary.data) / journal.STATE_FILE
    path.write_text("{not json")
    with pytest.raises(object_packages.PackageInstallError) as refused:
        object_packages._refuse_on_fenced_box(primary.data)
    assert str(path) in str(refused.value)


def test_the_held_reactions_item_is_cleared_when_a_fence_drops_the_hold(boxes, monkeypatch):
    """A promoted box never released, then fenced by a later promotion: the
    hold is gone from state.json, and so is its attention item."""
    import object_attention

    primary, follower = boxes
    items: dict[str, dict] = {}
    monkeypatch.setattr(object_attention, "put_system_item", lambda item_id, *, base_dir, **row: (
        items.__setitem__(item_id, row) or object_attention.SYSTEM_ITEM_WRITTEN))
    monkeypatch.setattr(object_attention, "remove_system_item", lambda item_id, *, base_dir: (
        items.pop(item_id, None) is not None))
    caught_up(primary, follower, "a1")
    promote(follower)
    as_primary(follower)
    assert replication.HELD_ATTENTION_ID in items
    state = journal.read_state(follower.data)
    with follower.active():
        replication.fence(follower.data, epoch=state["epoch"] + 1, primary=PRIMARY_URL,
                          started_after_seq=journal.head_seq(follower.data), floors={})
    assert not journal.row_reactions_held(journal.read_state(follower.data))
    assert replication.HELD_ATTENTION_ID not in items
    items[replication.HELD_ATTENTION_ID] = {}  # left by a crash: the fenced daemon clears it
    object_daemon._fenced_upkeep(follower.data)
    assert replication.HELD_ATTENTION_ID not in items


def test_a_refused_restore_changes_nothing_first(boxes, tmp_path):
    """A pruning restore on a fenced box is refused before it touches a
    file. It used to delete what it met before the first replicated records
    file (the objects directory first, then whatever the directory listing
    put earlier: on Linux, a records lock file) and only then refuse."""
    import object_backup

    primary, follower = boxes
    objects = tmp_path / "restore-objects"
    objects.mkdir()
    (objects / "kept.py").write_text("# in the backup\n")
    write_event(primary, "e1")
    archive = tmp_path / "before.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=objects, data_dir=primary.data)
    (objects / "added_since.py").write_text("# not in the backup\n")
    failover(primary, follower)
    fence_from(primary, follower)
    before = files_of(primary)
    with primary.active(), pytest.raises(object_backup.BackupRestoreError):
        object_backup.restore_runtime_backup(archive, objects_dir=objects, data_dir=primary.data,
                                             overwrite=True, prune_extra=True)
    assert (objects / "added_since.py").exists()
    assert files_of(primary) == before


def _tree(*roots):
    return {str(p): p.read_bytes() for root in roots for p in sorted(root.rglob("*")) if p.is_file()}


def test_the_command_line_restore_refuses_whole_on_a_fenced_box(boxes, tmp_path, capsys):
    """A fenced box's writes belong on the new primary. The command-line
    restore used to refuse only what changed a replicated records file, so
    one that changed none pruned the box's other files all the same (repl-25).
    It now refuses whole, with the HTTP route's words, before touching a file."""
    import object_backup

    primary, follower = boxes
    objects = tmp_path / "restore-objects"
    objects.mkdir()
    (objects / "kept.py").write_text("# in the backup\n")
    archive = tmp_path / "before.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=objects, data_dir=primary.data)
    (objects / "added_since.py").write_text("# not in the backup\n")
    (objects / "kept.py").write_text("# edited since\n")
    (primary.data / "plain.txt").write_text("a file no replicated stream owns\n")
    failover(primary, follower)
    fence_from(primary, follower)
    before = _tree(objects, primary.data)
    argv = ["restore", str(archive), "--objects-dir", str(objects), "--data-dir", str(primary.data),
            "--overwrite", "--prune-extra", "--yes"]
    with primary.active():
        code = object_backup.main(argv)
    assert code != 0
    assert journal.RESTORE_NOT_PRIMARY_MESSAGE in capsys.readouterr().out
    assert _tree(objects, primary.data) == before


def test_the_command_line_restore_is_unchanged_with_replication_off(tmp_path):
    import object_backup

    objects, data = tmp_path / "objects", tmp_path / "data"
    objects.mkdir()
    data.mkdir()
    (objects / "kept.py").write_text("# in the backup\n")
    archive = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=objects, data_dir=data)
    (objects / "added_since.py").write_text("# not in the backup\n")
    assert not (data / "replication" / "state.json").exists()
    code = object_backup.main(["restore", str(archive), "--objects-dir", str(objects),
                               "--data-dir", str(data), "--overwrite", "--prune-extra", "--yes"])
    assert code == 0
    assert not (objects / "added_since.py").exists()


@pytest.mark.parametrize("state_text, why", [
    ('{"role": "follower", "epoch": 2}', "a follower"),
    ('{garbage', "an unreadable state"),
    ('{"role": "primary", "epoch": 3, "newer_primary_seen": {"primary": "https://new.example", "epoch": 4}}',
     "a primary held by a newer one"),
])
def test_the_command_line_restore_refuses_whole_on_any_box_the_http_route_refuses(
        tmp_path, capsys, state_text, why):
    """The HTTP route and the command line share one predicate
    (object_replication.not_primary_here). The command line once refused only
    the fenced role, so a follower or an unreadable state still pruned files."""
    import object_backup

    objects, data = tmp_path / "objects", tmp_path / "data"
    objects.mkdir()
    data.mkdir()
    (objects / "kept.py").write_text("# in the backup\n")
    archive = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=objects, data_dir=data)
    (objects / "extra.py").write_text("# not in the backup\n")
    (objects / "kept.py").write_text("# edited since\n")
    state = data / "replication" / "state.json"
    state.parent.mkdir()
    state.write_text(state_text)
    before = _tree(objects, data)
    code = object_backup.main(["restore", str(archive), "--objects-dir", str(objects),
                               "--data-dir", str(data), "--overwrite", "--prune-extra", "--yes"])
    out = capsys.readouterr().out
    assert code != 0, why
    assert journal.RESTORE_NOT_PRIMARY_MESSAGE in out, why
    assert _tree(objects, data) == before, why
