"""The replication journal (object_replication_journal) and the record write
paths that feed it: replication plan, phase 1.

Every test here runs in process. The multi-process tests start plain
`python -c` children on the same data directory; nothing uses the network.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

import object_backup
import object_record_changes
import object_records
import object_replication_journal as journal

ROOT = Path(__file__).resolve().parents[1]

NOTES = {"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                                     {"name": "body", "type": "text"}]}
EVENTS = {"name": "events", "storage": "append",
          "fields": [{"name": "id"}, {"name": "created_at", "type": "text"},
                     {"name": "what", "type": "text"}]}
TAGS = {"name": "tags", "fields": [{"name": "id"}, {"name": "slug", "type": "text"}],
        "unique": [{"fields": ["slug"]}]}
INVS = {"name": "invs", "fields": [
    {"name": "id"}, {"name": "customer", "type": "text"},
    {"name": "total_cents", "type": "computed",
     "rollup": {"collection": "inv_lines", "fk_field": "invoice_id", "op": "sum",
                "field": "amount_cents"}}]}
INV_LINES = {"name": "inv_lines", "fields": [
    {"name": "id"}, {"name": "invoice_id", "type": "text"},
    {"name": "amount_cents", "type": "integer"}]}

ALL = "notes,events,tags,invs,inv_lines"


def _data(tmp_path: Path, *schemas: dict) -> Path:
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True, exist_ok=True)
    for schema in schemas or (NOTES, EVENTS, TAGS, INVS, INV_LINES):
        (data / "schemas" / f"{schema['name']}.json").write_text(json.dumps(schema))
    return data


@pytest.fixture
def replicated(monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, ALL)
    journal.forget()
    yield
    journal.forget()


def _entries(data: Path) -> list[dict]:
    return [entry for _line, entry in journal.read_entries(data)]


def _assert_replays(data: Path, tmp_path: Path, *collections: str) -> None:
    chain = journal.verify_chain(data)
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    for name in collections:
        assert journal.collection_digest(target, name) == journal.collection_digest(data, name), name
    assert chain["head_seq"] == chain["count"]


# --- entries, chain, replay ---------------------------------------------------------------


def test_every_record_write_appends_one_chained_entry(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    object_records.update_collection_record("notes", "n1", {"title": "b"}, base_dir=data)
    object_records.create_collection_record("notes", {"id": "n2", "title": "c", "extra_col": "x"},
                                            base_dir=data)
    object_records.delete_collection_record("notes", "n1", base_dir=data)
    entries = _entries(data)
    assert [e["seq"] for e in entries] == [1, 2, 3, 4]
    assert [e["body"]["action"] for e in entries] == ["create", "update", "create", "delete"]
    assert entries[0]["prev"] == ""
    assert all(e["epoch"] == 1 and e["stream"] == "notes" and e["kind"] == "record"
               for e in entries)
    # The change-log entry rides along, and is the one that was written.
    logged = object_record_changes.list_record_changes("notes", base_dir=data)["changes"]
    assert {c["change_id"] for c in logged} == {e["body"]["change"]["change_id"] for e in entries}
    # before/after are the stored rows; revs are theirs.
    assert entries[1]["body"]["before_rev"] == entries[0]["body"]["after_rev"]
    assert entries[3]["body"]["after"] is None and entries[3]["body"]["after_rev"] == ""
    _assert_replays(data, tmp_path, "notes")
    state = json.loads((data / "replication" / "state.json").read_text())
    assert state["role"] == "primary" and state["epoch"] == 1


def test_canonical_line_and_hash_chain(tmp_path, replicated):
    data = _data(tmp_path)
    for i in range(3):
        object_records.create_collection_record("notes", {"id": f"n{i}", "title": "ü"},
                                                base_dir=data)
    lines = [line for line, _e in journal.read_entries(data)]
    for previous, line in zip(lines, lines[1:]):
        entry = json.loads(line)
        assert entry["prev"] == journal.line_hash(previous)
        assert journal.encode_entry(entry) == line  # canonical: re-encoding is identity
    assert "ü".encode("utf-8") in lines[0]  # ensure_ascii=False


def test_verify_chain_catches_an_edited_entry(tmp_path, replicated):
    data = _data(tmp_path)
    for i in range(3):
        object_records.create_collection_record("notes", {"id": f"n{i}"}, base_dir=data)
    segment = journal._segments(data)[0]
    text = segment.read_bytes().replace(b'"id":"n1"', b'"id":"nX"', 1)
    segment.write_bytes(text)
    with pytest.raises(journal.ReplayError):
        journal.verify_chain(data)


def test_record_changes_false_is_still_journalled(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data,
                                            record_changes=False)
    object_records.update_collection_record("notes", "n1", {"title": "t"}, base_dir=data,
                                            record_changes=False)
    entries = _entries(data)
    assert len(entries) == 2 and all(e["body"]["change"] is None for e in entries)
    assert object_record_changes.list_record_changes("notes", base_dir=data)["total"] == 0
    _assert_replays(data, tmp_path, "notes")


def test_a_refused_write_leaves_no_entry(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("tags", {"id": "t1", "slug": "a"}, base_dir=data)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    head = journal.head(data)
    with pytest.raises(object_records.DuplicateRecordIdError):
        object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    with pytest.raises(object_records.UniqueConstraintError):
        object_records.create_collection_record("tags", {"id": "t2", "slug": "a"}, base_dir=data)
    with pytest.raises(object_records.VersionConflictError):
        object_records.update_collection_record("notes", "n1", {"title": "x"}, base_dir=data,
                                                expected_rev="0" * 64)
    with pytest.raises(object_records.RecordNotFoundError):
        object_records.delete_collection_record("notes", "nope", base_dir=data)
    assert journal.head(data) == head


def test_unreplicated_collection_is_not_journalled(tmp_path, monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "events")
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    assert not (data / "replication").exists()


def test_append_mode_compaction_and_chunked_prune(tmp_path, replicated, monkeypatch):
    monkeypatch.setattr(journal, "PRUNE_CHUNK", 2)
    data = _data(tmp_path)
    for i in range(6):
        object_records.create_collection_record(
            "events", {"id": f"e{i}", "created_at": f"2026-01-0{i + 1}", "what": "w"},
            base_dir=data)
    object_records.update_collection_record("events", "e5", {"what": "z"}, base_dir=data)
    before = journal.head(data)["seq"]
    object_records.compact_collection("events", base_dir=data)
    assert journal.head(data)["seq"] == before  # physical only: no entry
    result = object_records.prune_collection_records("events", keep_newer_than="2026-01-06",
                                                     base_dir=data)
    assert result["removed"] == 5
    prunes = [e for e in _entries(data) if e["kind"] == "prune"]
    assert [len(e["body"]["removed"]) for e in prunes] == [2, 2, 1]
    assert [e["body"]["part"] for e in prunes] == [[0, 3], [1, 3], [2, 3]]
    _assert_replays(data, tmp_path, "events")


def test_rollup_parent_update_is_its_own_entry(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("invs", {"id": "i1", "customer": "c"}, base_dir=data)
    object_records.create_collection_record("inv_lines", {"id": "l1", "invoice_id": "i1",
                                                          "amount_cents": "250"}, base_dir=data)
    object_records.create_collection_record("inv_lines", {"id": "l2", "invoice_id": "i1",
                                                          "amount_cents": "50"}, base_dir=data)
    object_records.delete_collection_record("inv_lines", "l1", base_dir=data)
    streams = [e["stream"] for e in _entries(data)]
    assert streams.count("invs") == 4  # the create and three recomputes
    assert object_records.get_collection_record("invs", "i1", base_dir=data)["total_cents"] == "50"
    _assert_replays(data, tmp_path, "invs", "inv_lines")


# --- concurrency -------------------------------------------------------------------------


def _child(data: Path, script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    child_env = dict(os.environ)
    child_env.update({journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: ALL})
    child_env.update(env or {})
    code = "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + textwrap.dedent(script)
    return subprocess.run([sys.executable, "-c", code, str(data)], env=child_env,
                          capture_output=True, text=True, timeout=120)


def test_seq_strictly_increasing_from_eight_processes(tmp_path, replicated):
    data = _data(tmp_path)
    script = textwrap.dedent("""
        import sys, object_records
        data, me = sys.argv[1], sys.argv[2]
        for i in range(25):
            object_records.create_collection_record("notes", {"id": f"p{me}-{i}"}, base_dir=data)
            object_records.update_collection_record("notes", f"p{me}-{i}", {"title": me},
                                                    base_dir=data)
    """)
    child_env = dict(os.environ)
    child_env.update({journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: ALL})
    code = "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + script
    procs = [subprocess.Popen([sys.executable, "-c", code, str(data), str(n)], env=child_env,
                              stderr=subprocess.PIPE, text=True) for n in range(8)]
    for proc in procs:
        _out, err = proc.communicate(timeout=180)
        assert proc.returncode == 0, err
    entries = _entries(data)
    assert [e["seq"] for e in entries] == list(range(1, 8 * 50 + 1))
    assert len(object_records.read_collection_records("notes", base_dir=data)) == 200
    _assert_replays(data, tmp_path, "notes")


def test_lock_order_journal_lock_is_last_and_takes_nothing(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    # 1. Nothing may be acquired under the journal lock.
    with journal._journal_lock(data):
        with pytest.raises(journal.JournalLockOrderError):
            with object_records._records_file_lock(data / "collections" / "notes" / "records.tsv"):
                pass
        with pytest.raises(journal.JournalLockOrderError):
            with object_records._check_locks(["x"], base_dir=data, collection="notes"):
                pass
        with pytest.raises(journal.JournalLockOrderError):
            with journal._journal_lock(data):
                pass
    # 2. Every write path takes the journal lock with a records lock held.
    depths: list[int] = []
    real = journal._journal_lock

    def spy(base_dir):
        depths.append(getattr(object_records._LOCK_STATE, "file_depth", 0))
        return real(base_dir)

    monkeypatch.setattr(journal, "_journal_lock", spy)
    object_records.create_collection_record("invs", {"id": "i1"}, base_dir=data)
    object_records.create_collection_record("inv_lines", {"id": "l1", "invoice_id": "i1",
                                                          "amount_cents": "1"}, base_dir=data)
    object_records.update_collection_record("inv_lines", "l1", {"amount_cents": "2"},
                                            base_dir=data)
    object_records.delete_collection_record("inv_lines", "l1", base_dir=data)
    object_records.create_collection_record("events", {"id": "e1", "created_at": "1"},
                                            base_dir=data)
    object_records.prune_collection_records("events", keep_newer_than="2", base_dir=data)
    assert depths and all(depth >= 1 for depth in depths), depths


# --- torn tails, crashes, compensation ---------------------------------------------------------


def test_torn_tail_is_dropped_by_the_next_appender(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    segment = journal._segments(data)[0]
    good = segment.read_bytes()
    with open(segment, "ab") as handle:
        handle.write(b'{"seq":2,"epoch":1,"prev":"')  # a writer died mid-line
    journal.forget()  # as a fresh process would see it
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    assert segment.read_bytes().startswith(good)
    assert [e["seq"] for e in _entries(data)] == [1, 2]
    # Cached view, new bytes with no newline: cut too.
    with open(segment, "ab") as handle:
        handle.write(b'{"seq":3')
    object_records.create_collection_record("notes", {"id": "n3"}, base_dir=data)
    assert [e["seq"] for e in _entries(data)] == [1, 2, 3]
    _assert_replays(data, tmp_path, "notes")


@pytest.mark.parametrize("fresh", [False, True])
def test_a_whole_line_that_is_not_an_entry_is_never_cut(tmp_path, replicated, fresh):
    """Only a last line with no newline may be torn. One that ends in its
    newline was written whole: it is damage, and replicated writes stop."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    segment = journal._segments(data)[0]
    with open(segment, "ab") as handle:
        handle.write(b"not json\n")
    damaged = segment.read_bytes()
    if fresh:
        journal.forget()  # a fresh process reads it from the end
    with pytest.raises(journal.JournalCorruptError):
        object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    assert segment.read_bytes() == damaged
    with pytest.raises(object_records.RecordNotFoundError):
        object_records.get_collection_record("notes", "n2", base_dir=data)
    events = [json.loads(line) for line in
              (data / "ops" / "events.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events if e["kind"] == "replication"] == [
        "journal_corrupt"]


def test_garbage_inside_the_journal_fails_closed(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    segment = journal._segments(data)[0]
    with open(segment, "ab") as handle:
        handle.write(b"not json\n")
    with pytest.raises(journal.JournalCorruptError):
        journal.head(data)
    segment.write_bytes(segment.read_bytes()[:-len(b"not json\n")])
    journal.forget()
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    lines = segment.read_bytes().split(b"\n")
    segment.write_bytes(b"\n".join([lines[0], b"garbage", lines[1], b""]))
    journal.forget()
    with pytest.raises((journal.ReplayError, journal.JournalCorruptError)):
        journal.verify_chain(data)


def _crash_child(data: Path, call: str) -> None:
    """Run ``call`` in a child whose data write never happens: the process
    dies right after the journal append, as a kill -9 would leave it."""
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


def test_journal_first_crash_is_undone_never_applied(tmp_path, replicated):
    """The writer died after its entry and before its data: nobody was told
    the write succeeded, so settling compensates it. It never comes back."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", {"title": "b"}, '
                       'base_dir=data)')
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    journal.forget()  # a restarted process
    assert journal.settle_tail(data, "notes") == "compensated"
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    assert [e["body"].get("compensates") for e in _entries(data)] == [None, None, 2]
    assert journal.settle_tail(data, "notes") == "none"  # settled
    journal.forget()
    assert journal.settle_tail(data, "notes") == "current"
    assert len(_entries(data)) == 3
    _assert_replays(data, tmp_path, "notes")


def test_another_process_crash_is_undone_by_the_next_writer(tmp_path, replicated):
    """This process has settled the collection already; a second process dies
    between its append and its data. The next write here compensates that
    entry first, and its own entry starts from the row as it is."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", {"title": "b"}, '
                       'base_dir=data)')
    updated = object_records.update_collection_record("notes", "n1", {"body": "c"}, base_dir=data)
    assert updated["title"] == "a" and updated["body"] == "c"
    assert [e["body"].get("compensates") for e in _entries(data)] == [None, None, 2, None]
    _assert_replays(data, tmp_path, "notes")


def test_a_failed_compensation_is_retried_and_nothing_is_resurrected(tmp_path, replicated,
                                                                     monkeypatch):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    _crash_child(data, 'object_records.update_collection_record("notes", "n1", {"title": "b"}, '
                       'base_dir=data)')
    journal.forget()
    real_append = journal.append

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(journal, "append", full)
    with pytest.raises(OSError):
        journal.settle_tail(data, "notes")
    with pytest.raises(OSError):  # fail closed: the write is refused
        object_records.update_collection_record("notes", "n1", {"body": "c"}, base_dir=data)
    monkeypatch.setattr(journal, "append", real_append)
    assert journal.settle_tail(data, "notes") == "compensated"
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    _assert_replays(data, tmp_path, "notes")


def test_torn_compensation_is_finished(tmp_path, replicated):
    """A compensating batch cut short: the next settle walks back to the
    batch it compensates and compensates the rows still missing."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    bodies = [journal.record_body(action="create", record_id=f"s{i}", before=None,
                                  after={"id": f"s{i}", "title": "", "body": ""},
                                  fields=["id", "title", "body"], change=None)
              for i in range(3)]
    for index, body in enumerate(bodies):
        body["part"] = [index, 3]
    batch = journal.append(data, [("notes", "record", body) for body in bodies])  # seqs 2-4
    undo = [journal.compensating_body(entry["body"], entry["seq"]) for entry in batch]
    for index, body in enumerate(undo):
        body["part"] = [index, 3]
    journal.append(data, [("notes", "record", undo[0])])  # only the first undo landed
    journal.forget()
    assert journal.settle_tail(data, "notes") == "compensated"
    compensates = [e["body"].get("compensates") for e in _entries(data)]
    assert compensates == [None, None, None, None, 2, 3, 4]
    assert [e["body"]["part"] for e in _entries(data)[-2:]] == [[0, 2], [1, 2]]
    journal.forget()
    assert journal.settle_tail(data, "notes") == "current"
    _assert_replays(data, tmp_path, "notes")


def test_crashed_prune_and_create_are_undone(tmp_path, replicated):
    data = _data(tmp_path)
    for i in range(3):
        object_records.create_collection_record(
            "events", {"id": f"e{i}", "created_at": f"2026-01-0{i + 1}"}, base_dir=data)
    _crash_child(data, 'object_records.prune_collection_records("events", '
                       'keep_newer_than="2026-01-03", base_dir=data)')
    _crash_child(data, 'object_records.create_collection_record("notes", {"id": "n9"}, '
                       'base_dir=data)')
    journal.forget()
    assert journal.settle_all(data) == {"events": "compensated", "notes": "compensated"}
    assert [r["id"] for r in object_records.read_collection_records("events", base_dir=data)] == [
        "e0", "e1", "e2"]
    with pytest.raises(object_records.RecordNotFoundError):
        object_records.get_collection_record("notes", "n9", base_dir=data)
    _assert_replays(data, tmp_path, "events", "notes")


def test_failed_data_write_appends_a_compensating_entry(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(object_records, "_persist_write", disk_full)
    with pytest.raises(OSError):
        object_records.update_collection_record("notes", "n1", {"title": "b"}, base_dir=data)
    with pytest.raises(OSError):
        object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    monkeypatch.undo()
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, ALL)
    entries = _entries(data)
    assert [(e["body"]["action"], e["body"].get("compensates")) for e in entries] == [
        ("create", None), ("update", None), ("update", 2), ("create", None), ("delete", 4)]
    assert entries[2]["body"]["after_rev"] == entries[1]["body"]["before_rev"]
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "a"
    journal.forget()
    assert journal.settle_tail(data, "notes") == "current"
    _assert_replays(data, tmp_path, "notes")


def test_write_that_landed_then_raised_is_not_compensated(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    object_records.create_collection_record("events", {"id": "e1", "created_at": "1",
                                                       "what": "a"}, base_dir=data)
    object_records.create_collection_record("events", {"id": "e2", "created_at": "1",
                                                       "what": "b"}, base_dir=data)

    def sidecar_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    # The row is appended, then the id sidecar update fails.
    monkeypatch.setattr(object_records, "_update_oidx_after_append", sidecar_full)
    with pytest.raises(OSError):
        object_records.update_collection_record("events", "e1", {"what": "x"}, base_dir=data)
    monkeypatch.setattr(object_records, "_update_oidx_after_append",
                        lambda *a, **k: None)
    assert [e["body"].get("compensates") for e in _entries(data)] == [None, None, None]
    assert object_records.get_collection_record("events", "e1", base_dir=data)["what"] == "x"
    _assert_replays(data, tmp_path, "events")


def test_torn_batch_is_undone_not_applied(tmp_path, replicated, monkeypatch):
    """A batch append (a seed, a chunked prune) cut short by a crash: its data
    write never started, so its committed parts are compensated."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    bodies = [journal.record_body(action="create", record_id=f"s{i}", before=None,
                                  after={"id": f"s{i}", "title": "", "body": ""},
                                  fields=["id", "title", "body"], change=None)
              for i in range(3)]
    for index, body in enumerate(bodies):
        body["part"] = [index, 3]
    journal.append(data, [("notes", "record", body) for body in bodies[:2]])  # part 2 never landed
    journal.forget()
    assert journal.settle_tail(data, "notes") == "compensated"
    assert [r["id"] for r in object_records.read_collection_records("notes", base_dir=data)] == ["n1"]
    assert [e["body"].get("compensates") for e in _entries(data)][-2:] == [2, 3]
    _assert_replays(data, tmp_path, "notes")


def test_divergence_is_reported_and_nothing_written(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    path = object_records.collection_records_file("notes", base_dir=data)
    path.write_text(path.read_text().replace("\ta\n", "\thand-edited\n"))
    journal.forget()
    assert journal.settle_tail(data, "notes") == "diverged"
    assert object_records.get_collection_record("notes", "n1", base_dir=data)["title"] == "hand-edited"
    events = (data / "ops" / "events.jsonl").read_text().splitlines()
    assert json.loads(events[-1])["kind"] == "replication"


# --- the tripwire ----------------------------------------------------------------------------


def test_tripwire_refuses_an_unjournalled_write(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    path = object_records.collection_records_file("notes", base_dir=data)
    with pytest.raises(journal.UnjournalledWriteError):
        object_records._write_collection_records("notes", path, ["id"], [{"id": "x"}])
    events = object_records.collection_records_file("events", base_dir=data)
    with pytest.raises(journal.UnjournalledWriteError):
        object_records._append_records_rows(events, ["_op", "id"], [{"_op": "", "id": "x"}])
    with journal.physical_only("notes"):
        object_records._write_collection_records("notes", path, ["id"], [{"id": "n1"}])
    with journal.physical_only("notes"), pytest.raises(journal.UnjournalledWriteError):
        object_records._append_records_rows(events, ["_op", "id"], [{"_op": "", "id": "x"}])


def test_tripwire_refuses_a_second_raw_write_under_one_entry(tmp_path, replicated):
    """recording() covers ONE data write: a nested raw write to the same
    stream inside it has no entry of its own."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    path = object_records.collection_records_file("notes", base_dir=data)
    real = object_records._write_collection_records

    def write_twice(collection, *args, **kwargs):
        real(collection, *args, **kwargs)
        real(collection, *args, **kwargs)

    object_records._write_collection_records = write_twice
    try:
        with pytest.raises(journal.UnjournalledWriteError):
            object_records.update_collection_record("notes", "n1", {"title": "b"}, base_dir=data)
    finally:
        object_records._write_collection_records = real
    with journal.recording("notes"):
        real("notes", path, ["id"], [{"id": "n1"}])
        with pytest.raises(journal.UnjournalledWriteError):
            real("notes", path, ["id"], [{"id": "n1"}])
    with journal.recording("events"), pytest.raises(journal.UnjournalledWriteError):
        real("notes", path, ["id"], [{"id": "n1"}])


def test_tripwire_is_inert_with_the_flag_off(tmp_path, monkeypatch):
    monkeypatch.delenv(journal.ENABLE_ENV, raising=False)
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    path = tmp_path / "collections" / "notes" / "records.tsv"
    object_records._write_collection_records("notes", path, ["id"], [{"id": "x"}])


# --- the state file, epochs, restore --------------------------------------------------------


def test_not_primary_refuses_the_write_before_any_data(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    state_path = data / "replication" / "state.json"
    state = json.loads(state_path.read_text())
    state["role"] = "fenced"
    state_path.write_text(json.dumps(state))
    with pytest.raises(journal.NotPrimaryError):
        object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    assert [r["id"] for r in object_records.read_collection_records("notes", base_dir=data)] == ["n1"]


def test_missing_state_with_entries_fails_closed(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    (data / "replication" / "state.json").unlink()
    journal.forget()
    with pytest.raises(journal.JournalCorruptError):
        object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)


def test_bump_epoch_writes_state_then_marker(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    marker = journal.bump_epoch(data, "restore")
    assert marker["seq"] == 2 and marker["epoch"] == 2 and marker["kind"] == "epoch"
    assert marker["body"] == {"epoch": 2, "started_after_seq": 1, "reason": "restore"}
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    assert _entries(data)[-1]["epoch"] == 2
    journal.verify_chain(data)
    # redo looks only inside the current epoch.
    journal.forget()
    assert journal.settle_tail(data, "notes") == "current"


def _backup(data: Path, tmp_path: Path, name: str) -> Path:
    out = tmp_path / f"{name}.tar.gz"
    object_backup.create_runtime_backup(out, objects_dir=tmp_path / "objects", data_dir=data)
    return out


def test_backup_skips_and_restore_preserves_the_replication_dir(tmp_path, replicated):
    (tmp_path / "objects").mkdir()
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    archive = _backup(data, tmp_path, "b1")
    with tarfile.open(archive) as handle:
        assert not [n for n in handle.getnames() if n.startswith("data/replication")]
    assert "replication" not in object_backup.RUNTIME_DATA_DIRS
    assert object_backup.is_package_restore_preserved("data/replication/state.json")
    journal_bytes = journal._segments(data)[0].read_bytes()
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)
    assert journal._segments(data)[0].read_bytes() == journal_bytes  # unchanged: nothing restored
    # An archive that carries the directory is refused outright.
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as handle:
        info = tarfile.TarInfo("data/replication/state.json")
        payload = b"{}"
        info.size = len(payload)
        import io
        handle.addfile(info, io.BytesIO(payload))
    assert not object_backup.verify_runtime_backup(bad).ok


def test_restore_of_a_replicated_collection_starts_new_epochs(tmp_path, replicated):
    (tmp_path / "objects").mkdir()
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    archive = _backup(data, tmp_path, "b1")
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)
    markers = [e for e in _entries(data) if e["kind"] == "epoch"]
    assert [(m["epoch"], m["body"]["reason"]) for m in markers] == [(2, "restore"), (3, "restore")]
    assert journal.read_state(data)["epoch"] == 3
    assert [r["id"] for r in object_records.read_collection_records("notes", base_dir=data)] == ["n1"]
    journal.forget()
    assert journal.settle_tail(data, "notes") == "none"
    # A restore that changes no replicated file starts no epoch.
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)
    assert journal.read_state(data)["epoch"] == 3


def test_restore_that_prunes_a_replicated_collection_starts_an_epoch(tmp_path, replicated):
    (tmp_path / "objects").mkdir()
    data = _data(tmp_path)
    object_records.create_collection_record("tags", {"id": "t1", "slug": "s"}, base_dir=data)
    archive = _backup(data, tmp_path, "b1")
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)
    assert not object_records.collection_records_file("notes", base_dir=data).exists()
    assert journal.read_state(data)["epoch"] == 3


def test_a_marker_lost_after_the_state_write_is_written_by_the_next_append(tmp_path, replicated):
    """bump_epoch writes state.json, then the marker. Dying between leaves
    the state's epoch ahead of the journal: the next settle writes the
    missing marker before anything else."""
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    state_file = journal.replication_dir(data) / journal.STATE_FILE
    state = json.loads(state_file.read_text())
    state.update(epoch=2, epoch_started_after_seq=1, epoch_reason="restore")
    state_file.write_text(json.dumps(state))  # as if killed before the marker
    journal.forget()
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    entries = _entries(data)
    assert [(e["seq"], e["kind"], e["epoch"]) for e in entries] == [
        (1, "record", 1), (2, "epoch", 2), (3, "record", 2)]
    assert entries[1]["body"] == {"epoch": 2, "started_after_seq": 1, "reason": "restore"}
    # The settle at startup writes it too, with no write needed.
    state.update(epoch=3, epoch_started_after_seq=3)
    state_file.write_text(json.dumps(state))
    journal.forget()
    journal.settle_all(data)
    assert [(e["kind"], e["epoch"]) for e in _entries(data)][-1] == ("epoch", 3)
    assert journal.verify_chain(data)["head_seq"] == 4


def test_a_restore_killed_part_way_is_finished_at_startup(tmp_path, replicated):
    (tmp_path / "objects").mkdir()
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    archive = _backup(data, tmp_path, "b1")
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    script = f"""
        import os, sys, object_backup
        real = object_backup._write_restored_file
        def write_then_die(destination, payload, member):
            real(destination, payload, member)
            if destination.name == "records.tsv":
                os._exit(9)  # kill -9 after the first replicated file
        object_backup._write_restored_file = write_then_die
        object_backup.restore_runtime_backup({str(archive)!r}, objects_dir={str(tmp_path / "objects")!r},
                                             data_dir=sys.argv[1], overwrite=True, prune_extra=True)
    """
    result = _child(data, script)
    assert result.returncode == 9, result.stderr
    state = journal.read_state(data)
    assert state["epoch"] == 2 and state["restore_in_progress"] is True
    journal.forget()
    assert journal.settle_all(data)["@restore"].startswith("finished")
    state = journal.read_state(data)
    assert state["epoch"] == 3 and "restore_in_progress" not in state
    markers = [e for e in _entries(data) if e["kind"] == "epoch"]
    assert [(m["epoch"], m["body"]["reason"]) for m in markers] == [(2, "restore"), (3, "restore")]
    assert "@restore" not in journal.settle_all(data)  # done once
    # A restore that is still running (its lock held) is left alone.
    state_file = journal.replication_dir(data) / journal.STATE_FILE
    state_file.write_text(json.dumps({**state, "restore_in_progress": True}))
    journal.forget()
    with journal.restore_lock(data):
        assert journal.finish_interrupted_restore(data) is False
    assert journal.read_state(data)["epoch"] == 3


def test_a_finished_restore_clears_its_flag(tmp_path, replicated):
    (tmp_path / "objects").mkdir()
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    archive = _backup(data, tmp_path, "b1")
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)
    assert "restore_in_progress" not in journal.read_state(data)


# --- flags and options --------------------------------------------------------------------------


def test_fsync_is_off_by_default_and_on_by_option(tmp_path, replicated, monkeypatch):
    data = _data(tmp_path)
    calls: list[int] = []
    real = os.fsync
    monkeypatch.setattr(journal.os, "fsync", lambda fd: (calls.append(fd), real(fd)))
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data)
    first = len(calls)  # state.json's creation is fsynced once
    object_records.create_collection_record("notes", {"id": "n2"}, base_dir=data)
    assert len(calls) == first
    monkeypatch.setenv(journal.FSYNC_ENV, "true")
    object_records.create_collection_record("notes", {"id": "n3"}, base_dir=data)
    assert len(calls) == first + 1


def _write_script(data: Path, tmp_path: Path) -> None:
    """A fixed write script touching every record write path but the seed."""
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    object_records.update_collection_record("notes", "n1", {"title": "b", "body": "x\ty"},
                                            base_dir=data)
    object_records.create_collection_record("notes", {"id": "n2", "title": "c"}, base_dir=data)
    object_records.delete_collection_record("notes", "n2", base_dir=data)
    object_records.create_collection_record("invs", {"id": "i1"}, base_dir=data)
    object_records.create_collection_record("inv_lines", {"id": "l1", "invoice_id": "i1",
                                                          "amount_cents": "3"}, base_dir=data)
    for i in range(4):
        object_records.create_collection_record(
            "events", {"id": f"e{i}", "created_at": f"2026-01-0{i + 1}"}, base_dir=data)
    object_records.update_collection_record("events", "e3", {"what": "w"}, base_dir=data,
                                            record_changes=False)
    object_records.compact_collection("events", base_dir=data)
    object_records.prune_collection_records("events", keep_newer_than="2026-01-03", base_dir=data)
    (tmp_path / "objects").mkdir(exist_ok=True)
    archive = tmp_path / "script.tar.gz"
    object_backup.create_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data)
    object_records.create_collection_record("notes", {"id": "n3"}, base_dir=data)
    object_backup.restore_runtime_backup(archive, objects_dir=tmp_path / "objects", data_dir=data,
                                         overwrite=True, prune_extra=True)


def _tree(data: Path) -> dict[str, bytes]:
    return {
        path.relative_to(data).as_posix(): path.read_bytes()
        for path in sorted(data.rglob("*"))
        if path.is_file() and not path.name.endswith(".lock")
    }


def test_flag_off_is_byte_identical_and_makes_no_directory(tmp_path, monkeypatch):
    """The same script with the feature off and on: off makes no
    data/replication/, and every data file but the journal's is the same
    bytes either way (time and ids pinned), so the journal changes nothing
    it does not own. Off, no journal function past the flag check runs."""
    stamps = iter(range(10_000))
    monkeypatch.setattr(object_record_changes, "_utc_timestamp", lambda: "2026-12-04T00:00:00+00:00")
    monkeypatch.setattr(object_record_changes, "_change_id",
                        lambda *a: f"c{next(stamps):05d}")

    def run(flag: bool, where: Path) -> dict[str, bytes]:
        nonlocal stamps
        stamps = iter(range(10_000))
        if flag:
            monkeypatch.setenv(journal.ENABLE_ENV, "true")
        else:
            monkeypatch.delenv(journal.ENABLE_ENV, raising=False)
        monkeypatch.setenv(journal.COLLECTIONS_ENV, ALL)
        journal.forget()
        where.mkdir()
        data = _data(where)
        _write_script(data, where)
        return _tree(data)

    def refuse(*args, **kwargs):
        raise AssertionError("journal code ran with the feature off")

    with monkeypatch.context() as patch:
        for name in ("append", "newest_unsettled", "bump_epoch", "_journal_lock"):
            patch.setattr(journal, name, refuse)
        off = run(False, tmp_path / "off")
    on = run(True, tmp_path / "on")
    assert not [name for name in off if name.startswith("replication/")]
    assert [name for name in on if name.startswith("replication/")]
    on = {name: data for name, data in on.items() if not name.startswith("replication/")}
    assert sorted(off) == sorted(on)
    for name in off:
        assert off[name] == on[name], name


def test_replay_and_digest_detect_a_difference(tmp_path, replicated):
    data = _data(tmp_path)
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"}, base_dir=data)
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.collection_digest(target, "notes") == journal.collection_digest(data, "notes")
    path = object_records.collection_records_file("notes", base_dir=target)
    path.write_text(path.read_text().replace("\ta\n", "\tb\n"))
    assert journal.collection_digest(target, "notes") != journal.collection_digest(data, "notes")


# --- package seed (replication plan, row 10) -----------------------------------------------


def _seed_package(tmp_path: Path, seed: str) -> Path:
    root = tmp_path / "packages"
    package = root / "seeder"
    (package / "schemas").mkdir(parents=True)
    (package / "seed").mkdir()
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "seeder", "name": "Seeder", "version": "0.1.0", "objects": [],
        "schemas": [{"collection": "contacts", "path": "schemas/contacts.json"}],
        "permissions": [], "migrations": [],
        "seed": [{"collection": "contacts", "path": "seed/contacts.tsv"}],
    }))
    (package / "schemas" / "contacts.json").write_text(
        '{"name":"contacts","fields":[{"name":"id","type":"text"}]}\n')
    (package / "seed" / "contacts.tsv").write_text(seed)
    return root


def test_package_seed_is_journalled_one_create_per_row(tmp_path, monkeypatch):
    import object_packages

    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "contacts")
    journal.forget()
    data = tmp_path / "data"
    root = _seed_package(tmp_path, "id\tname\nc1\tAlice\nc2\tBob\n")
    object_packages.install_package("seeder", root=root, base_dir=data,
                                    object_roots=[tmp_path / "objects"])
    entries = _entries(data)
    assert [(e["body"]["action"], e["body"]["id"], e["body"]["part"]) for e in entries] == [
        ("create", "c1", [0, 2]), ("create", "c2", [1, 2])]
    changes = object_record_changes.list_record_changes("contacts", base_dir=data)["changes"]
    assert {c["change_id"] for c in changes} == {e["body"]["change"]["change_id"] for e in entries}
    assert all(c["actor"] == "package-install:seeder" for c in changes)
    _assert_replays(data, tmp_path, "contacts")


def test_package_seed_with_a_repeated_id_is_refused_when_replicated(tmp_path, monkeypatch):
    import object_packages

    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "contacts")
    data = tmp_path / "data"
    root = _seed_package(tmp_path, "id\tname\nc1\tAlice\nc1\tBob\n")
    with pytest.raises(object_packages.PackageInstallError):
        object_packages.install_package("seeder", root=root, base_dir=data,
                                        object_roots=[tmp_path / "objects"])
    assert not object_records.collection_records_file("contacts", base_dir=data).exists()
