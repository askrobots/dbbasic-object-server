"""A records-cache entry parsed while a torn tail was on disk must not
become the place the next read starts folding from.

A full parse of an append-mode file drops a torn tail (a final row with no
newline: a writer died mid-append) from the records, but the cache entry it
stored said it covered the whole file, torn bytes included
(_cache_entry stored covered_bytes = signature[1]). The next writer -- in
another process -- first repairs the tail (_repair_torn_tail truncates the
fragment in place, same inode) and then appends its row. The file grew
past the stale covered_bytes on the same inode, so this process's next read
took the incremental branch (_try_incremental_cache_entry) and parsed from
there: partway into the new row, not at its start. The rest of that row,
read as a row, shifted every column left -- the new record was missing,
and a record whose id was one of its VALUES appeared instead.

Every "other process" here is a real one (a subprocess, a fresh
interpreter), as in tests/test_append_cache_foreign_writer.py: the bug is
about what one process's memory believes after another process wrote.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import object_records

REPO_ROOT = str(Path(__file__).resolve().parents[1])

_OTHER = """\
import sys
sys.path.insert(0, sys.argv[1])
import object_records
data_dir, record_id, value, note = sys.argv[2:6]
object_records.create_collection_record(
    "events", {"id": record_id, "value": value, "note": note}, base_dir=data_dir, roots=[])
"""


@pytest.fixture
def data_dir(tmp_path):
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "events.json").write_text(json.dumps({
        "name": "events", "storage": "append",
        "fields": [{"name": "id"}, {"name": "value", "type": "text"},
                   {"name": "note", "type": "text"}]}))
    (tmp_path / "_other.py").write_text(_OTHER)
    return data


def elsewhere(data_dir, record_id, value, note):
    done = subprocess.run(
        [sys.executable, str(data_dir.parent / "_other.py"), REPO_ROOT, str(data_dir),
         record_id, value, note],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def records_file(data_dir):
    return object_records.collection_records_file("events", base_dir=data_dir)


def stored(data_dir):
    return {row["id"]: (row["value"], row["note"])
            for row in object_records.read_collection_records("events", base_dir=data_dir, roots=[])}


def on_disk(data_dir):
    """What a process with no cache at all reads: the file is the truth."""
    object_records._RECORDS_CACHE.clear()
    object_records._OIDX_CACHE.clear()
    return stored(data_dir)


@pytest.mark.parametrize("fragment", [
    b"x",                                   # torn one byte in
    b"\tdead\tpart",                        # torn inside the second field
    b'\tq\t"an open',                       # torn inside an open quote
], ids=["one-byte", "mid-value", "open-quote"])
def test_a_row_another_process_appends_after_repairing_a_torn_tail_reads_whole(
        data_dir, fragment):
    object_records.create_collection_record(
        "events", {"id": "e1", "value": "ours", "note": ""}, base_dir=data_dir, roots=[])
    with records_file(data_dir).open("ab") as handle:    # a writer died mid-append
        handle.write(fragment)
    # This process reads the torn file -- e1 only -- and caches what it read.
    assert stored(data_dir) == {"e1": ("ours", "")}
    inode = records_file(data_dir).stat().st_ino

    elsewhere(data_dir, "e2", "theirs", "some note text")   # repairs, then appends

    assert records_file(data_dir).stat().st_ino == inode    # in place: the incremental case
    expected = {"e1": ("ours", ""), "e2": ("theirs", "some note text")}
    assert stored(data_dir) == expected                     # the reader holding the entry
    assert object_records.get_collection_record(
        "events", "e2", base_dir=data_dir, roots=[])["note"] == "some note text"
    assert on_disk(data_dir) == expected


def test_an_untorn_file_still_folds_only_the_new_rows(data_dir):
    """The fix must not cost the path it guards: with no torn tail, another
    process's append is still folded incrementally, not by a full parse."""
    object_records.create_collection_record(
        "events", {"id": "e1", "value": "ours", "note": ""}, base_dir=data_dir, roots=[])
    assert stored(data_dir) == {"e1": ("ours", "")}
    folds = object_records._INCREMENTAL_CACHE_FOLDS

    elsewhere(data_dir, "e2", "theirs", "n")

    assert stored(data_dir) == {"e1": ("ours", ""), "e2": ("theirs", "n")}
    assert object_records._INCREMENTAL_CACHE_FOLDS == folds + 1
