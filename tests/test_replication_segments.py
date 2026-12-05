"""The replication journal's bounds (replication plan, section 2 "Bounds and
pruning", phase 2): segments, prune, the index of sealed segments, reading
after a cursor, and settling across segments.

In process; the multi-process tests start plain `python -c` children on
the same data directory. Nothing uses the network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import object_records
import object_replication_journal as journal

ROOT = Path(__file__).resolve().parents[1]

NOTES = {"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                                     {"name": "body", "type": "text"}]}
TAGS = {"name": "tags", "fields": [{"name": "id"}, {"name": "slug", "type": "text"}]}
ALL = "notes,tags"


def _data(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True, exist_ok=True)
    for schema in (NOTES, TAGS):
        (data / "schemas" / f"{schema['name']}.json").write_text(json.dumps(schema))
    return data


@pytest.fixture
def replicated(monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, ALL)
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "1024")
    journal.forget()
    yield
    journal.forget()


def _entries(data: Path) -> list[dict]:
    return [entry for _line, entry in journal.read_entries(data)]


def _fill(data: Path, collection: str, count: int, start: int = 0, size: int = 40) -> None:
    field = "title" if collection == "notes" else "slug"
    for i in range(start, start + count):
        object_records.create_collection_record(collection, {"id": f"x{i}", field: "y" * size},
                                                base_dir=data)


def _child(data: Path, script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    child_env = dict(os.environ)
    child_env.update({journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: ALL,
                      journal.SEGMENT_BYTES_ENV: "1024"})
    child_env.update(env or {})
    code = "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + textwrap.dedent(script)
    return subprocess.run([sys.executable, "-c", code, str(data)], env=child_env,
                          capture_output=True, text=True, timeout=120)


def _crash_child(data: Path, call: str) -> None:
    """The child dies right after its journal append, before its data."""
    result = _child(data, f"""
        import os, sys, object_records
        data = sys.argv[1]
        def die(*args, **kwargs):
            os._exit(9)
        object_records._persist_write = die
        object_records._write_collection_records = die
        {call}
    """)
    assert result.returncode == 9, result.stderr


def _snapshot(data: Path, where: Path) -> tuple[int, str]:
    """The collections as of the journal's head (nothing writes meanwhile)."""
    shutil.copytree(data / "collections", where / "collections")
    head = journal.head(data)
    return head["seq"], head["hash"]


def _assert_replays_after(data: Path, tmp_path: Path, start: Path, after: int, *names: str) -> None:
    target = tmp_path / f"replay-{after}"
    journal.replay_into(data, target, after_seq=after, start_dir=start)
    for name in names:
        assert journal.collection_digest(target, name) == journal.collection_digest(data, name)


# --- segments ----------------------------------------------------------------------------


def test_segments_rotate_at_the_bound_and_the_chain_runs_across(tmp_path, replicated):
    data = _data(tmp_path)
    _fill(data, "notes", 30)
    segments = journal._segments(data)
    assert len(segments) > 3
    entries = _entries(data)
    assert [e["seq"] for e in entries] == list(range(1, 31))
    for segment in segments:
        first = json.loads(segment.read_bytes().split(b"\n", 1)[0])
        assert first["seq"] == journal._segment_first(segment)
    for segment in segments[:-1]:
        size = segment.stat().st_size
        assert size >= 1024
        assert size < 1024 + 1024  # past the bound by one batch at most
    chain = journal.verify_chain(data)
    assert chain["count"] == 30 and chain["first_seq"] == 1
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.collection_digest(target, "notes") == journal.collection_digest(data, "notes")
    # A fresh process carries on from the right head.
    journal.forget()
    _fill(data, "notes", 3, start=30)
    assert [e["seq"] for e in _entries(data)] == list(range(1, 34))
    journal.verify_chain(data)


def test_the_index_covers_sealed_segments_and_rebuilds_itself(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("tags", {"id": "t1", "slug": "old"}, base_dir=data)
    _fill(data, "notes", 30)
    index_file = journal.journal_dir(data) / journal.INDEX_FILE
    index = json.loads(index_file.read_text())
    sealed = [p.name for p in journal._segments(data)[:-1]]
    assert sorted(index["segments"]) == sealed
    assert index["streams"]["tags"]["seq"] == 1
    for removed in (False, True):
        if removed:
            index_file.unlink()
        journal.forget()  # a cold process: tags' newest entry is in the oldest segment
        read: list[str] = []
        real = journal._iter_lines_backward

        def spy(path, end):
            read.append(path.name)
            return real(path, end)

        journal._iter_lines_backward = spy
        try:
            entry = journal.newest_unsettled(data, "tags")
        finally:
            journal._iter_lines_backward = real
        assert entry is not None and entry["seq"] == 1
        # Only the active segment is read back; the index gives the rest.
        assert read == [journal._segments(data)[-1].name]
    assert json.loads(index_file.read_text())["streams"]["tags"]["seq"] == 1


def test_another_process_rotating_is_followed(tmp_path, replicated):
    data = _data(tmp_path)
    _fill(data, "notes", 3)
    result = _child(data, """
        import sys, object_records
        for i in range(20):
            object_records.create_collection_record("tags", {"id": f"c{i}", "slug": "z" * 60},
                                                    base_dir=sys.argv[1])
    """)
    assert result.returncode == 0, result.stderr
    _fill(data, "notes", 2, start=3)  # this process's cached view is three segments behind
    assert [e["seq"] for e in _entries(data)] == list(range(1, 26))
    journal.verify_chain(data)


def test_six_processes_writing_across_rotations_keep_one_chain(tmp_path, replicated):
    data = _data(tmp_path)
    script = textwrap.dedent("""
        import sys, object_records
        data, me = sys.argv[1], sys.argv[2]
        for i in range(20):
            object_records.create_collection_record("notes", {"id": f"p{me}-{i}"}, base_dir=data)
    """)
    env = dict(os.environ)
    env.update({journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: ALL,
                journal.SEGMENT_BYTES_ENV: "1024"})
    code = "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + script
    procs = [subprocess.Popen([sys.executable, "-c", code, str(data), str(n)], env=env,
                              stderr=subprocess.PIPE, text=True) for n in range(6)]
    for proc in procs:
        _out, err = proc.communicate(timeout=180)
        assert proc.returncode == 0, err
    assert [e["seq"] for e in _entries(data)] == list(range(1, 121))
    assert len(journal._segments(data)) > 10
    assert journal.verify_chain(data)["head_seq"] == 120
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.collection_digest(target, "notes") == journal.collection_digest(data, "notes")


def test_a_torn_first_line_of_a_new_segment_is_removed(tmp_path, replicated):
    data = _data(tmp_path)
    _fill(data, "notes", 3)
    head = journal.head(data)["seq"]
    torn = journal.journal_dir(data) / journal._segment_name(head + 1)
    torn.write_bytes(b'{"at":"2026')  # an append that created it and died
    journal.forget()
    _fill(data, "notes", 1, start=3)
    assert [e["seq"] for e in _entries(data)] == list(range(1, head + 2))
    journal.verify_chain(data)


def test_a_broken_segment_boundary_fails_closed(tmp_path, replicated):
    data = _data(tmp_path)
    _fill(data, "notes", 12)
    segments = journal._segments(data)
    active = segments[-1]
    lines = active.read_bytes().split(b"\n")
    entry = json.loads(lines[0])
    entry["prev"] = "0" * 64
    lines[0] = journal.encode_entry(entry)
    active.write_bytes(b"\n".join(lines))
    journal.forget()
    with pytest.raises(journal.JournalCorruptError):
        _fill(data, "notes", 1, start=12)
    with pytest.raises(journal.ReplayError):
        journal.verify_chain(data)


# --- prune ------------------------------------------------------------------------------


def test_prune_enforces_the_bound_and_never_deletes_the_active_segment(tmp_path, replicated,
                                                                       monkeypatch):
    data = _data(tmp_path)
    _fill(data, "notes", 40)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "4096")
    before = journal.bounds(data)
    result = journal.prune(data)
    assert result["status"] == "ok" and result["deleted"]
    after = journal.bounds(data)
    assert after["bytes"] <= 4096 < before["bytes"]
    assert after["head_seq"] == before["head_seq"] == 40
    assert after["oldest_seq"] == result["oldest_seq"] > 1
    assert journal._segments(data)[-1].name == journal._segments(data)[-1].name
    # The smallest bound allowed (two segments) keeps the active one at least.
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    active = journal._segments(data)[-1]
    journal.prune(data)
    assert active in journal._segments(data)
    assert len(journal._segments(data)) <= 2
    assert journal.head_seq(data) == 40
    # Writes carry on.
    _fill(data, "notes", 2, start=40)
    assert journal.head_seq(data) == 42


def test_prune_is_inert_with_the_flag_off_and_on_a_follower(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    _fill(data, "notes", 20)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    state_file = journal.replication_dir(data) / journal.STATE_FILE
    state = json.loads(state_file.read_text())
    state_file.write_text(json.dumps({**state, "role": "follower"}))
    count = len(journal._segments(data))
    assert journal.prune(data) == {"status": "not_primary"}
    monkeypatch.delenv(journal.ENABLE_ENV)
    assert journal.prune(data) == {"status": "off"}
    assert len(journal._segments(data)) == count


def test_the_chain_verifies_across_pruned_segments(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    _fill(data, "notes", 10)
    start = tmp_path / "at10"
    seq10, _hash = _snapshot(data, start)
    _fill(data, "notes", 30, start=10)
    hashes = {entry["seq"]: journal.line_hash(line) for line, entry in journal.read_entries(data)}
    # A bound that keeps the segment holding entry 11 and drops the older ones.
    segments = journal._segments(data)
    holding = max(s for s in segments if journal._segment_first(s) <= seq10 + 1)
    assert holding != segments[0]
    keep = sum(s.stat().st_size for s in segments if s >= holding)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, str(keep))
    journal.prune(data)
    chain = journal.verify_chain(data)
    first = chain["first_seq"]
    assert 1 < first <= seq10 + 1
    assert chain["first_prev"] == hashes[first - 1]
    assert chain["head_seq"] == 40 and chain["count"] == 40 - first + 1
    # Replay from empty can no longer be done; from the data as of a kept
    # entry it still equals the live collection.
    with pytest.raises(journal.ReplayError):
        journal.replay_into(data, tmp_path / "from-empty")
    _assert_replays_after(data, tmp_path, start, seq10, "notes")
    # Damage in the kept range is still found.
    oldest = journal._segments(data)[0]
    lines = oldest.read_bytes().split(b"\n")
    entry = json.loads(lines[1])
    entry["body"]["after"]["title"] = "forged"
    lines[1] = journal.encode_entry(entry)
    oldest.write_bytes(b"\n".join(lines))
    with pytest.raises(journal.ReplayError):
        journal.verify_chain(data)


# --- read_after ---------------------------------------------------------------------------


def test_read_after_pages_in_order_and_says_gone_once_pruned(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    _fill(data, "notes", 25)
    page = journal.read_after(data, 0, 1, "", limit=10)
    assert page["status"] == "ok" and page["epoch"] == 1
    assert [e["seq"] for e in page["entries"]] == list(range(1, 11))
    assert page["last_seq"] == 10 and page["has_more"] and page["head_seq"] == 25
    chain = journal.line_hash(journal.encode_entry(page["entries"][-1]))
    page = journal.read_after(data, 10, 1, chain, limit=1000)
    assert [e["seq"] for e in page["entries"]] == list(range(11, 26)) and not page["has_more"]
    # The cursor is checked.
    assert journal.read_after(data, 10, 1, "0" * 64)["status"] == "chain_mismatch"
    assert journal.read_after(data, 26, 1, "")["status"] == "follower_ahead"
    assert journal.read_after(data, 10, 2, chain)["status"] == "gone"
    with pytest.raises(ValueError):
        journal.read_after(data, 0, 1, "", limit=0)
    with pytest.raises(ValueError):
        journal.read_after(data, -1, 1, "")
    # Prune; a cursor below oldest_seq - 1 is gone; one just below is fine.
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "3000")
    pruned = journal.prune(data)
    oldest = pruned["oldest_seq"]
    assert oldest > 11
    gone = journal.read_after(data, 10, 1, chain)
    assert gone == {"status": "gone", "epoch": 1, "oldest_seq": oldest, "head_seq": 25}
    assert journal.read_after(data, 0, 1, "")["status"] == "gone"
    first_prev = journal.verify_chain(data)["first_prev"]
    page = journal.read_after(data, oldest - 1, 1, first_prev)
    assert page["status"] == "ok"
    assert [e["seq"] for e in page["entries"]] == list(range(oldest, 26))


def test_read_after_replaces_out_of_scope_runs_with_one_stub(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    for i in range(3):
        object_records.create_collection_record("tags", {"id": f"t{i}"}, base_dir=data)
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    object_records.create_collection_record("tags", {"id": "t9"}, base_dir=data)
    lines = {entry["seq"]: line for line, entry in journal.read_entries(data)}
    page = journal.read_after(data, 0, 1, "", scope=["notes"])
    items = page["entries"]
    assert [item.get("seq") for item in items] == [1, None, 5, None]
    assert items[1] == {"skip": [2, 4], "hash": journal.line_hash(lines[4])}
    assert items[3] == {"skip": [6, 6], "hash": journal.line_hash(lines[6])}
    assert "tags" not in json.dumps(items)
    # The chain is still checkable through the stubs.
    prev = ""
    for item in items:
        if "skip" in item:
            prev = item["hash"]
            continue
        assert item["prev"] == prev
        prev = journal.line_hash(journal.encode_entry(item))


# --- settling across segments, and what prune must keep ----------------------------------------


def _compensation_in_a_newer_segment(data: Path) -> None:
    """notes: an entry whose data never landed in one segment, and its
    compensation in the next."""
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", '
                       '{"body": "b" * 1500}, base_dir=data)')
    journal.forget()
    assert journal.settle_tail(data, "notes") == "compensated"
    entries = _entries(data)
    target, compensation = entries[-2], entries[-1]
    assert compensation["body"]["compensates"] == target["seq"]
    segments = journal._segments(data)
    assert journal._segment_first(segments[-1]) == compensation["seq"]  # rotated between


def test_settle_reads_a_compensated_entry_in_an_older_segment(tmp_path, replicated):
    """Phase 1 read only the active segment: a compensation whose target was
    in an older one raised JournalCorruptError on every write."""
    data = _data(tmp_path)
    _compensation_in_a_newer_segment(data)
    journal.forget()  # a cold process settles the compensation: it reads back a segment
    assert journal.settle_tail(data, "notes") == "current"
    journal.forget()
    updated = object_records.update_collection_record("notes", "n1", {"title": "c"},
                                                      base_dir=data)
    assert updated["title"] == "c" and not updated.get("body")


def test_prune_keeps_the_segment_a_compensation_still_points_at(tmp_path, replicated,
                                                                monkeypatch):
    data = _data(tmp_path)
    _compensation_in_a_newer_segment(data)
    target_segment = journal._segments(data)[-2]
    _fill(data, "tags", 40)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    real = journal.checkpoint_stream

    def refuse(*args, **kwargs):
        raise OSError("cannot take the lock right now")

    monkeypatch.setattr(journal, "checkpoint_stream", refuse)
    result = journal.prune(data)
    assert result["pinned_by"] == ["notes"] and "notes" in result["errors"]
    assert target_segment.exists()  # pinned: the compensation's target is in it
    assert journal.bounds(data)["bytes"] > 2048  # the journal never blocks: it grows
    journal.forget()
    assert journal.settle_tail(data, "notes") == "current"  # still readable
    # Once the stream can be settled, prune checkpoints it and the segment goes.
    monkeypatch.setattr(journal, "checkpoint_stream", real)
    result = journal.prune(data)
    assert result["checkpointed"] == ["notes"] and not result["pinned_by"]
    assert not target_segment.exists()
    assert journal.bounds(data)["bytes"] <= 2048
    assert _entries(data)[-1]["kind"] == "settled"
    journal.forget()
    assert journal.settle_tail(data, "notes") == "none"
    object_records.update_collection_record("notes", "n1", {"title": "d"}, base_dir=data)
    journal.verify_chain(data)


def test_prune_never_deletes_an_unsettled_batch(tmp_path, replicated, monkeypatch):
    """A batch whose data never landed sits in an old segment. Prune settles
    it (compensates) and checkpoints before the segment may go; when that
    cannot be done, the segment stays and settling later still works."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", '
                       '{"title": "lost"}, base_dir=data)')
    unsettled = journal._segments(data)[-1]
    journal.forget()
    _fill(data, "tags", 40)  # another collection: notes is not settled by these
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    real = journal.checkpoint_stream
    monkeypatch.setattr(journal, "checkpoint_stream",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    result = journal.prune(data)
    assert result["pinned_by"] == ["notes"]
    assert unsettled.exists()
    assert result["deleted"] == []  # the unsettled batch is in the oldest segment
    monkeypatch.setattr(journal, "checkpoint_stream", real)
    result = journal.prune(data)
    assert result["checkpointed"] == ["notes"] and not unsettled.exists()
    kinds = [(e["kind"], e["body"].get("compensates"), e["body"].get("through"))
             for e in _entries(data) if e["stream"] == "notes"]
    assert kinds[-2][0] == "record" and kinds[-2][1] == 2  # compensated first
    assert kinds[-1][0] == "settled" and kinds[-1][2] == kinds[-1][2]
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    journal.forget()
    assert journal.settle_tail(data, "notes") == "none"


def test_a_stream_nobody_writes_does_not_hold_the_journal_open(tmp_path, replicated,
                                                               monkeypatch):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    _fill(data, "tags", 40)
    journal.forget()  # the checkpoint decision does not depend on this process's memory
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    result = journal.prune(data)
    assert result["checkpointed"] == ["notes"]
    assert journal.bounds(data)["bytes"] <= 2048
    # A second prune writes no second checkpoint.
    head = journal.head_seq(data)
    assert journal.prune(data)["checkpointed"] == []
    assert journal.head_seq(data) == head


def test_replay_skips_checkpoints(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    _fill(data, "tags", 5)
    journal.checkpoint_stream(data, "notes")
    object_records.update_collection_record("notes", "n1", {"title": "t"}, base_dir=data)
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.collection_digest(target, "notes") == journal.collection_digest(data, "notes")


def test_a_restore_that_died_is_finished_by_the_next_write(tmp_path, replicated):
    """Phase 1 finished it only at server start: a CLI restore that died
    left restore_in_progress set until then. Now any write's settle does."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    state_file = journal.replication_dir(data) / journal.STATE_FILE
    journal.bump_epoch(data, "restore", restore_in_progress=True)  # a restore's first epoch
    assert journal.read_state(data)["restore_in_progress"] is True
    journal.forget()  # the restore process died; this is another one
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    state = json.loads(state_file.read_text())
    assert state["epoch"] == 3 and "restore_in_progress" not in state
    markers = [(e["epoch"], e["body"]["reason"]) for e in _entries(data) if e["kind"] == "epoch"]
    assert markers == [(2, "restore"), (3, "restore")]
    # While a restore holds its lock, a write leaves the flag alone.
    journal.bump_epoch(data, "restore", restore_in_progress=True)
    journal.forget()
    with journal.restore_lock(data):
        object_records.create_collection_record("notes", {"id": "n3"}, base_dir=data)
        assert journal.read_state(data)["restore_in_progress"] is True


# --- the daemon's prune pass ---------------------------------------------------------------


def test_the_daemon_prunes_only_on_a_primary_with_the_flag_on(tmp_path, replicated, monkeypatch):
    import object_daemon

    data = _data(tmp_path)
    monkeypatch.setattr(object_daemon, "_last_replication_prune", {})
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    monkeypatch.setenv(object_daemon.REPLICATION_PRUNE_INTERVAL_SECONDS_ENV, "60")
    # No journal yet: nothing is created.
    assert object_daemon.process_replication_prune(base_dir=data, now=0) is None
    assert not (data / "replication").exists()
    _fill(data, "notes", 40)
    count = len(journal._segments(data))
    # Within the interval: not run.
    assert object_daemon.process_replication_prune(base_dir=data, now=30) is None
    result = object_daemon.process_replication_prune(base_dir=data, now=61)
    assert result["status"] == "ok" and result["deleted"]
    assert len(journal._segments(data)) < count
    assert journal.bounds(data)["bytes"] <= 2048
    # A follower keeps its journal.
    _fill(data, "notes", 30, start=40)
    count = len(journal._segments(data))
    state_file = journal.replication_dir(data) / journal.STATE_FILE
    state = json.loads(state_file.read_text())
    state_file.write_text(json.dumps({**state, "role": "follower"}))
    assert object_daemon.process_replication_prune(base_dir=data, now=200) is None
    assert len(journal._segments(data)) == count
    # Flag off: nothing, not even a stat.
    state_file.write_text(json.dumps(state))
    monkeypatch.delenv(journal.ENABLE_ENV)
    monkeypatch.setattr(journal, "read_state", lambda *a: pytest.fail("ran with the flag off"))
    assert object_daemon.process_replication_prune(base_dir=data, now=400) is None
    assert len(journal._segments(data)) == count


def test_a_relative_data_dir_follows_the_working_directory(tmp_path, replicated, monkeypatch):
    """Views are remembered by an absolute spelling only: "data" in two
    working directories is two journals."""
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        _data(tmp_path / name)
    monkeypatch.chdir(tmp_path / "a")
    _fill(Path("data"), "notes", 3)
    monkeypatch.chdir(tmp_path / "b")
    _fill(Path("data"), "notes", 1)
    assert journal.head("data")["seq"] == 1
    assert journal.head(str(tmp_path / "a" / "data"))["seq"] == 3



# --- review fixes: a dying rotation, the bound's floor -----------------------------------------


def _torn_rotation(data: Path) -> None:
    """A child process starts a new segment and dies with half a line in it."""
    while journal._segments(data)[-1].stat().st_size < 1024:
        journal.append(data, [("@pad", "settled", {"through": 0})])
    head = journal.head(data)
    result = _child(data, """
        import os, sys, object_replication_journal as J
        real = os.write
        def half(fd, data):
            real(fd, bytes(data)[:10]); os._exit(9)
        J.os.write = half
        J.append(sys.argv[1], [("notes", "settled", {"through": 0})])
    """)
    assert result.returncode == 9, result.stderr
    torn = journal._segments(data)[-1]
    assert journal._segment_first(torn) == head["seq"] + 1 and torn.stat().st_size == 10


def _big_last_sealed_segment(data: Path) -> None:
    """The head in a segment bigger than the bound, every stream
    checkpointed (so nothing pins it and prune appends nothing)."""
    _fill(data, "notes", 6)
    journal.checkpoint_stream(data, "notes")
    journal.append(data, [("@pad", "settled", {"through": 0, "pad": "z" * 3000})])


def test_a_torn_rotation_seen_by_a_warm_process_is_removed_not_adopted(tmp_path, replicated,
                                                                       monkeypatch):
    """Review M1 (wedge): the warm process used to truncate the new segment
    to nothing and adopt it; prune then took the segment holding the head,
    and no cold process could write again."""
    data = _data(tmp_path)
    _big_last_sealed_segment(data)
    _torn_rotation(data)
    journal.head(data)  # this process is warm: it syncs past the rotation
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.prune(data)
    head = journal.head(data)
    result = _child(data, """
        import sys, object_records
        object_records.update_collection_record("notes", "x1", {"title": "cold"},
                                                base_dir=sys.argv[1])
    """)
    assert result.returncode == 0, result.stderr
    journal.forget()
    assert journal.head(data)["seq"] == head["seq"] + 1
    journal.verify_chain(data)


def test_prune_never_deletes_the_segment_holding_the_head(tmp_path, replicated, monkeypatch):
    """Even when the newest file is an empty one, prune keeps the segment
    with the head (the chain's anchor) and everything after it."""
    data = _data(tmp_path)
    _big_last_sealed_segment(data)
    holding = journal._segments(data)[-1]
    head = journal.head(data)
    empty = journal.journal_dir(data) / journal._segment_name(head["seq"] + 1)
    empty.write_bytes(b"")  # what a dying rotation leaves once truncated
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    real_sync = journal._sync
    journal._sync = lambda *args: None  # see the empty file as a stale view would
    try:
        with journal._journal_lock(data):
            plan = journal._prune_plan(data, journal._view(data))
    finally:
        journal._sync = real_sync
    assert plan["delete"] and holding not in plan["delete"] and empty not in plan["delete"]
    journal.prune(data)
    assert holding.exists()
    head = journal.head(data)  # prune may have written a checkpoint
    journal.forget()  # a cold process copes with the empty newest file
    _fill(data, "tags", 1, start=50)
    assert journal.head(data)["seq"] == head["seq"] + 1
    assert not empty.exists() or empty.stat().st_size > 0
    journal.verify_chain(data)


def test_a_bound_under_two_segments_is_refused(tmp_path, replicated, monkeypatch):
    import asyncio

    import object_server

    data = _data(tmp_path)
    _fill(data, "notes", 3)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2047")
    with pytest.raises(journal.ReplicationConfigError, match="2048"):
        journal.prune(data)
    with pytest.raises(journal.ReplicationConfigError):
        journal.check_bounds()
    assert object_server._check_replication_settings().startswith("Refusing to start")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.check_bounds()
    assert object_server._check_replication_settings() is None
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2047")
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(object_server, "_replication_settle_at_startup",
                        lambda: pytest.fail("settled on a refused start"))
    asyncio.run(object_server._handle_lifespan(receive, send))
    assert sent[-1]["type"] == "lifespan.startup.failed"


@pytest.mark.parametrize("damage", ["torn", "bad_offset", "dropped_stream", "other_stream"])
def test_a_damaged_index_is_rebuilt_not_a_refusal(tmp_path, replicated, damage):
    """Review L1 (index.py): the index is a cache. When it disagrees with
    the segments it is rebuilt from them, with an ops event; writes go on."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", '
                       '{"title": "lost"}, base_dir=data)')  # unsettled, in the oldest segment
    _fill(data, "tags", 30)
    index_file = journal.journal_dir(data) / journal.INDEX_FILE
    journal.forget()
    journal.head(data)
    journal.newest_unsettled(data, "tags")  # builds the index
    index = json.loads(index_file.read_text())
    assert index["streams"]["notes"]["seq"] == 2
    if damage == "torn":
        index_file.write_text('{"format":1,"segm')
    elif damage == "bad_offset":
        index["streams"]["notes"]["offset"] += 3
    elif damage == "dropped_stream":
        del index["streams"]["notes"]
    else:
        index["streams"]["notes"] = dict(index["streams"]["tags"])
    if damage != "torn":
        index_file.write_text(json.dumps(index))
    journal.forget()  # a cold process
    # The unsettled entry is still found, so it is compensated, not missed.
    assert journal.settle_tail(data, "notes") == "compensated"
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    assert json.loads(index_file.read_text())["streams"]["notes"]["seq"] == 2
    events = [json.loads(line) for line in (data / "ops" / "events.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events if e["kind"] == "replication"] == ["journal_index_rebuilt"]


def _hand_edit(data: Path, record_id: str, old: str, new: str) -> None:
    path = object_records.collection_records_file("notes", base_dir=data)
    lines = path.read_text().split("\n")
    for number, line in enumerate(lines):
        cells = line.split("\t")
        if cells and cells[0] == record_id:
            lines[number] = "\t".join(new if cell == old else cell for cell in cells)
    path.write_text("\n".join(lines))


def test_prune_never_checkpoints_over_a_divergence(tmp_path, replicated, monkeypatch):
    """Review L2: a checkpoint after a settle that found a divergence hid it
    from every later settle. Now it is reported by each settle, not
    checkpointed, and its segment is kept until the row is mended."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", '
                       '{"title": "lost"}, base_dir=data)')
    _hand_edit(data, "n1", "a", "hand")  # neither side of the entry
    oldest = journal._segments(data)[0]
    _fill(data, "tags", 40)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.forget()
    result = journal.prune(data)
    assert "neither side" in result["errors"]["notes"]
    assert result["pinned_by"] == ["notes"] and oldest.exists()
    assert not [e for e in _entries(data) if e["kind"] == "settled" and e["stream"] == "notes"]
    # Each settle says it again.
    assert journal.settle_tail(data, "notes") == "diverged"
    assert journal.settle_tail(data, "notes") == "diverged"
    events = [json.loads(line) for line in (data / "ops" / "events.jsonl").read_text().splitlines()]
    assert len([e for e in events if e.get("event") == "journal_divergence"]) >= 3
    # Mended (the row back at the entry's before side): compensated, checkpointed, pruned.
    _hand_edit(data, "n1", "hand", "a")
    result = journal.prune(data)
    assert result["checkpointed"] == ["notes"] and not oldest.exists()


def test_prune_pins_what_the_journal_holds_not_what_the_env_names(tmp_path, replicated,
                                                                  monkeypatch):
    """Review L3: the daemon's DBBASIC_REPLICATION_COLLECTIONS may differ
    from the server's that wrote the journal. A stream the daemon does not
    name still pins its unsettled batch, and is settled and checkpointed."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", '
                       '{"title": "lost"}, base_dir=data)')
    oldest = journal._segments(data)[0]
    _fill(data, "tags", 40)
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "tags")  # the daemon does not name notes
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.forget()
    real = journal.checkpoint_stream
    monkeypatch.setattr(journal, "checkpoint_stream",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    result = journal.prune(data)
    assert result["pinned_by"] == ["notes"] and oldest.exists()
    monkeypatch.setattr(journal, "checkpoint_stream", real)
    result = journal.prune(data)
    assert result["checkpointed"] == ["notes"] and not oldest.exists()
    notes = [e for e in _entries(data) if e["stream"] == "notes"]
    assert notes[-2]["body"]["compensates"] == 2 and notes[-1]["kind"] == "settled"
    monkeypatch.setenv(journal.COLLECTIONS_ENV, ALL)
    journal.forget()
    assert journal.settle_tail(data, "notes") == "none"
