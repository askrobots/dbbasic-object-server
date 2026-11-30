"""The permission audit log is bounded, and bounding it loses nothing but the oldest segments.

One line is appended per permission check (one per request, 55 per search),
and the file used to grow for as long as the server ran. It now rotates the
way object logs do: by size, into gzip segments, keeping the newest N.

What must hold: no entry is lost or duplicated by a rotation (not with
several writers, and not with one that was mid-append when the file was
cut); readers still see the newest entries across the cut; only whole
segments beyond the keep count are ever deleted; and a rotation that cannot
complete never costs the entry being written.
"""

import gzip
import json
import os
import threading
from pathlib import Path

import pytest

import object_permission_audit as audit


def entry(n: int, **extra) -> dict:
    return {"n": n, "action": "read", "collection": "notes", "decision": {"allowed": n % 2 == 0},
            "pad": "x" * 60, **extra}


def append(data_dir: Path, n: int, **extra) -> None:
    audit.append_permission_audit(entry(n, **extra), data_dir)


def all_numbers(data_dir: Path) -> list[int]:
    """Every entry on disk, oldest first: segments in order, then the active file."""
    numbers: list[int] = []
    for segment in audit.list_rotated_audit_files(data_dir):
        opener = gzip.open if segment.name.endswith(".gz") else open
        with opener(segment, "rt", encoding="utf-8") as handle:
            numbers += [json.loads(line)["n"] for line in handle if line.strip()]
    active = audit.audit_path(data_dir)
    if active.exists():
        numbers += [json.loads(line)["n"] for line in active.read_text().splitlines() if line.strip()]
    return numbers


@pytest.fixture
def small(monkeypatch):
    """Rotate at about ten entries so a test can cross several rotations."""
    monkeypatch.setenv(audit.AUDIT_MAX_BYTES_ENV, "1500")
    monkeypatch.delenv(audit.AUDIT_KEEP_ROTATED_ENV, raising=False)


def test_nothing_rotates_below_the_default_limit(tmp_path):
    data_dir = tmp_path / "data"
    for n in range(200):
        append(data_dir, n)
    assert audit.list_rotated_audit_files(data_dir) == []
    assert audit.DEFAULT_AUDIT_MAX_BYTES == 10 * 1024 * 1024
    assert audit.DEFAULT_AUDIT_KEEP_ROTATED == 32
    assert all_numbers(data_dir) == list(range(200))


def test_the_active_file_stays_near_the_limit_and_no_entry_is_lost_or_repeated(tmp_path, small):
    data_dir = tmp_path / "data"
    for n in range(300):
        append(data_dir, n)
        assert audit.audit_path(data_dir).stat().st_size < 1500 + 250
    segments = audit.list_rotated_audit_files(data_dir)
    assert len(segments) > 5
    assert all_numbers(data_dir) == list(range(300))


def test_segments_are_compressed_one_rotation_after_they_are_cut(tmp_path, small):
    """The newest segment stays plain: an append that was already under way
    when the file was cut still lands in it. Everything older is gzip."""
    data_dir = tmp_path / "data"
    for n in range(100):
        append(data_dir, n)
    segments = audit.list_rotated_audit_files(data_dir)
    assert [s.name.endswith(".jsonl.gz") for s in segments] == [True] * (len(segments) - 1) + [False]
    assert all(s.name.startswith("audit-") for s in segments)
    assert sorted(s.name for s in segments) == [s.name for s in segments]
    leftovers = [p.name for p in audit.audit_path(data_dir).parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_an_append_under_way_when_the_file_is_cut_is_not_lost(tmp_path, small):
    """Appends take no lock. A worker that opened the active file just
    before another worker rotated it writes into the renamed segment."""
    data_dir = tmp_path / "data"
    for n in range(8):
        append(data_dir, n)
    slow_writer = audit.audit_path(data_dir).open("a", encoding="utf-8")
    n = 8
    try:
        while not audit.list_rotated_audit_files(data_dir):
            append(data_dir, n)  # up to and including the cut of the file it holds
            n += 1
        slow_writer.write(json.dumps(entry(1000)) + "\n")
    finally:
        slow_writer.close()
    [segment] = audit.list_rotated_audit_files(data_dir)
    assert not segment.name.endswith(".gz"), "the segment just cut stays plain"
    while not audit.list_rotated_audit_files(data_dir)[0].name.endswith(".gz"):
        append(data_dir, n)  # the next cut compresses the segment the slow writer wrote into
        n += 1
    numbers = all_numbers(data_dir)
    assert sorted(numbers) == sorted([*range(n), 1000])
    assert numbers.count(1000) == 1


def test_an_append_stalled_until_its_segment_is_compressed_is_not_lost(tmp_path, small, monkeypatch):
    """The newest segment is compressed only at the next cut, "a whole file
    of appends later". That is not a guarantee: a worker descheduled
    between opening the active file and writing to it can wake after the
    next cut has copied its file and unlinked it. CI lost lines this way on
    3.14t. Here the writer is held at exactly that point (after its open,
    before its lock) until the file it opened has been cut AND compressed."""
    data_dir = tmp_path / "data"
    for n in range(3):
        append(data_dir, n)
    opened = threading.Event()
    resume = threading.Event()
    real_lock = audit._lock
    stalled = []

    def lock(handle, *, shared):
        if shared and threading.current_thread().name == "stalled" and not stalled:
            stalled.append(os.fstat(handle.fileno()).st_ino)
            opened.set()
            assert resume.wait(30)
        return real_lock(handle, shared=shared)

    monkeypatch.setattr(audit, "_lock", lock)
    writer = threading.Thread(target=append, args=(data_dir, 1000), name="stalled")
    writer.start()
    assert opened.wait(30)
    n = 3
    try:
        # Append until the inode the writer holds is gone: cut, then compressed.
        while any(os.stat(s).st_ino == stalled[0] for s in
                  [audit.audit_path(data_dir), *audit.list_rotated_audit_files(data_dir)]
                  if not s.name.endswith(".gz")):
            append(data_dir, n)
            n += 1
    finally:
        resume.set()
        writer.join(30)
    numbers = all_numbers(data_dir)
    assert sorted(numbers) == sorted([*range(n), 1000])


def test_only_whole_segments_beyond_the_keep_count_are_deleted(tmp_path, small, monkeypatch):
    monkeypatch.setenv(audit.AUDIT_KEEP_ROTATED_ENV, "3")
    data_dir = tmp_path / "data"
    for n in range(400):
        append(data_dir, n)
    segments = audit.list_rotated_audit_files(data_dir)
    assert len(segments) == 3
    kept = all_numbers(data_dir)
    assert kept == list(range(kept[0], 400)), "what is kept is one unbroken, newest run"
    assert 0 < kept[0] < 400


def test_keep_zero_keeps_every_segment(tmp_path, small, monkeypatch):
    monkeypatch.setenv(audit.AUDIT_KEEP_ROTATED_ENV, "0")
    data_dir = tmp_path / "data"
    for n in range(600):
        append(data_dir, n)
    assert len(audit.list_rotated_audit_files(data_dir)) > 32
    assert all_numbers(data_dir) == list(range(600))


def test_a_limit_of_zero_turns_rotation_off(tmp_path, monkeypatch):
    monkeypatch.setenv(audit.AUDIT_MAX_BYTES_ENV, "0")
    data_dir = tmp_path / "data"
    for n in range(300):
        append(data_dir, n)
    assert audit.list_rotated_audit_files(data_dir) == []
    assert all_numbers(data_dir) == list(range(300))


def test_an_unreadable_setting_falls_back_to_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv(audit.AUDIT_MAX_BYTES_ENV, "plenty")
    monkeypatch.setenv(audit.AUDIT_KEEP_ROTATED_ENV, "many")
    assert audit._max_bytes() == audit.DEFAULT_AUDIT_MAX_BYTES
    assert audit._keep_rotated() == audit.DEFAULT_AUDIT_KEEP_ROTATED


def test_readers_see_the_newest_entries_across_a_rotation(tmp_path, small):
    """Right after a cut the active file is empty. The newest entries did
    not go anywhere, so a reader must still be given them."""
    data_dir = tmp_path / "data"
    for n in range(95):
        append(data_dir, n)
        newest = audit.get_permission_audit(data_dir, limit=20)
        assert [e["n"] for e in newest] == list(range(max(0, n - 19), n + 1)), f"after entry {n}"
    everything = audit.get_permission_audit(data_dir, limit=1000)
    assert [e["n"] for e in everything] == list(range(95))


def test_filters_reach_back_through_the_segments(tmp_path, small):
    data_dir = tmp_path / "data"
    for n in range(120):
        append(data_dir, n, collection="rare" if n in (3, 40, 77) else "notes")
    rare = audit.get_permission_audit(data_dir, limit=10, collection="rare")
    assert [e["n"] for e in rare] == [3, 40, 77]
    denied = audit.get_permission_audit(data_dir, limit=5, allowed=False)
    assert [e["n"] for e in denied] == [111, 113, 115, 117, 119]
    assert audit.get_permission_audit(data_dir, limit=5, collection="never") == []


def test_reading_before_any_rotation_is_what_it_always_was(tmp_path):
    data_dir = tmp_path / "data"
    assert audit.get_permission_audit(data_dir) == []
    for n in range(30):
        append(data_dir, n)
    active = audit.audit_path(data_dir)
    with active.open("a") as handle:
        handle.write("\n{ not json\n")
    append(data_dir, 30)
    assert [e["n"] for e in audit.get_permission_audit(data_dir, limit=4)] == [27, 28, 29, 30]
    with pytest.raises(ValueError):
        audit.get_permission_audit(data_dir, limit=0)


def test_a_segment_left_in_both_forms_by_a_crash_is_read_once_and_cleaned_up(tmp_path, small):
    """A crash between "compressed copy in place" and "plain copy removed"
    leaves the same segment twice. It must not be counted twice, and the
    next rotation removes the leftover."""
    data_dir = tmp_path / "data"
    for n in range(60):
        append(data_dir, n)
    plain = [s for s in audit.list_rotated_audit_files(data_dir) if not s.name.endswith(".gz")][0]
    with plain.open("rb") as source, gzip.open(str(plain) + ".gz", "wb") as target:
        target.write(source.read())
    assert all_numbers(data_dir) == list(range(60))
    assert [e["n"] for e in audit.get_permission_audit(data_dir, limit=1000)] == list(range(60))
    for n in range(60, 100):
        append(data_dir, n)
    assert not plain.exists()
    assert all_numbers(data_dir) == list(range(100))


def test_a_clock_set_back_still_cuts_a_segment_that_sorts_last(tmp_path, small, monkeypatch):
    data_dir = tmp_path / "data"
    for n in range(40):
        append(data_dir, n)

    class Earlier(audit.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2001, 1, 1, tzinfo=tz)

    monkeypatch.setattr(audit, "datetime", Earlier)
    for n in range(40, 120):
        append(data_dir, n)
    assert all_numbers(data_dir) == list(range(120))
    assert [e["n"] for e in audit.get_permission_audit(data_dir, limit=1000)] == list(range(120))


def test_a_rotation_that_cannot_complete_still_writes_the_entry(tmp_path, small, monkeypatch):
    """Disk full or a permissions problem while rotating must not lose the
    decision being recorded, and must not fail the request."""
    data_dir = tmp_path / "data"
    for n in range(12):
        append(data_dir, n)

    def no_rename(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(audit.os, "replace", no_rename)
    for n in range(12, 40):
        append(data_dir, n)
    monkeypatch.undo()
    monkeypatch.setenv(audit.AUDIT_MAX_BYTES_ENV, "1500")
    append(data_dir, 40)
    assert all_numbers(data_dir) == list(range(41))
    assert len(audit.list_rotated_audit_files(data_dir)) >= 1


def test_several_threads_appending_through_rotations_lose_and_repeat_nothing(tmp_path, small, monkeypatch):
    monkeypatch.setenv(audit.AUDIT_KEEP_ROTATED_ENV, "0")  # this is about cuts, not retention
    data_dir = tmp_path / "data"
    per_thread, threads = 150, 6

    def writer(t: int) -> None:
        for i in range(per_thread):
            append(data_dir, t * 1000 + i)

    workers = [threading.Thread(target=writer, args=(t,)) for t in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    numbers = all_numbers(data_dir)
    assert sorted(numbers) == sorted(t * 1000 + i for t in range(threads) for i in range(per_thread))
    for t in range(threads):
        mine = [n for n in numbers if n // 1000 == t]
        assert mine == sorted(mine), "each writer's entries stay in the order it wrote them"
    assert len(audit.list_rotated_audit_files(data_dir)) > 10


def test_several_processes_appending_through_rotations_lose_and_repeat_nothing(tmp_path, small, monkeypatch):
    """The server runs as several workers, and they rotate the same file."""
    monkeypatch.setenv(audit.AUDIT_KEEP_ROTATED_ENV, "0")  # this is about cuts, not retention
    import subprocess
    import sys

    data_dir = tmp_path / "data"
    code = (
        "import sys, object_permission_audit as a\n"
        "t = int(sys.argv[2])\n"
        "for i in range(120):\n"
        "    a.append_permission_audit({'n': t * 1000 + i, 'pad': 'x' * 80}, sys.argv[1])\n"
    )
    root = str(Path(audit.__file__).resolve().parent)
    env = dict(os.environ, PYTHONPATH=root)
    procs = [subprocess.Popen([sys.executable, "-c", code, str(data_dir), str(t)], env=env) for t in range(4)]
    assert [proc.wait(timeout=120) for proc in procs] == [0, 0, 0, 0]
    numbers = all_numbers(data_dir)
    assert sorted(numbers) == sorted(t * 1000 + i for t in range(4) for i in range(120))
    assert len(audit.list_rotated_audit_files(data_dir)) > 5
