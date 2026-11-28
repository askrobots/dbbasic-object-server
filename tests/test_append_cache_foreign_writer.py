"""An append-mode write after ANOTHER process's append must not poison
this process's records cache.

Found while racing real processes against a `unique` constraint. A fast
append does not re-read the file: it derives the new cache entry from the
PRIOR entry plus its own row (_refresh_records_cache_after_append). That is
only true if the prior entry described the file as it stood just before the
append. When another process (a pool worker, the daemon, the CLI) had
appended in between, the prior entry was already stale -- and the new entry
was built from it anyway and stamped with the file's CURRENT signature. A
stale entry fails its signature check and is re-read; this one passed it.
From then on, in this process:

  * the other process's record did not exist: lists omitted it, a get by id
    answered "not found";
  * the duplicate-id check passed for it, so a create with that id was
    accepted -- and in append mode a second row with an id is an UPDATE, so
    the other process's record was silently overwritten.

The cache comment in object_records says "a new signature paired with old
content is structurally impossible". This was the one path where it was not.

Every "other process" here is a real one (subprocess, fresh interpreter):
the bug is about what a second writer does to the first one's memory.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import object_records

REPO_ROOT = str(Path(__file__).resolve().parents[1])

_OTHER = """\
import json, sys
sys.path.insert(0, sys.argv[1])
import object_records
data_dir, action, record_id = sys.argv[2], sys.argv[3], sys.argv[4]
if action == "create":
    object_records.create_collection_record(
        "events", {"id": record_id, "value": "theirs"}, base_dir=data_dir, roots=[])
elif action == "update":
    object_records.update_collection_record(
        "events", record_id, {"value": "theirs"}, base_dir=data_dir, roots=[])
elif action == "delete":
    object_records.delete_collection_record("events", record_id, base_dir=data_dir, roots=[])
"""


@pytest.fixture
def data_dir(tmp_path):
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "events.json").write_text(json.dumps({
        "name": "events", "storage": "append",
        "fields": [{"name": "id"}, {"name": "value", "type": "text"}]}))
    (tmp_path / "_other.py").write_text(_OTHER)
    return data


def elsewhere(data_dir, action, record_id):
    done = subprocess.run(
        [sys.executable, str(data_dir.parent / "_other.py"), REPO_ROOT, str(data_dir),
         action, record_id],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def create(data_dir, record_id, value="ours"):
    return object_records.create_collection_record(
        "events", {"id": record_id, "value": value}, base_dir=data_dir, roots=[])


def stored(data_dir):
    return {row["id"]: row["value"]
            for row in object_records.read_collection_records("events", base_dir=data_dir, roots=[])}


def on_disk(data_dir):
    """What a process with no cache at all reads: the file is the truth."""
    object_records._RECORDS_CACHE.clear()
    object_records._OIDX_CACHE.clear()
    return stored(data_dir)


def test_a_record_another_process_appended_survives_this_ones_next_append(data_dir):
    create(data_dir, "e1")                      # this process's cache is warm
    elsewhere(data_dir, "create", "e2")
    create(data_dir, "e3")                      # a fast append over a stale prior entry

    assert stored(data_dir) == {"e1": "ours", "e2": "theirs", "e3": "ours"}
    assert object_records.get_collection_record(
        "events", "e2", base_dir=data_dir, roots=[])["value"] == "theirs"


def test_an_id_another_process_created_cannot_be_created_again_here(data_dir):
    """The consequence that loses data: in append mode a second row for an
    id folds as an update, so the accepted duplicate overwrote their record."""
    create(data_dir, "e1")
    elsewhere(data_dir, "create", "e2")
    create(data_dir, "e3")

    with pytest.raises(object_records.DuplicateRecordIdError):
        create(data_dir, "e2", value="ours-overwriting-theirs")
    assert on_disk(data_dir) == {"e1": "ours", "e2": "theirs", "e3": "ours"}


def test_another_processs_update_and_delete_are_seen_after_this_ones_next_append(data_dir):
    create(data_dir, "e1")
    create(data_dir, "e2")
    elsewhere(data_dir, "update", "e1")
    elsewhere(data_dir, "delete", "e2")
    create(data_dir, "e3")

    assert stored(data_dir) == {"e1": "theirs", "e3": "ours"}
    with pytest.raises(object_records.RecordNotFoundError):
        object_records.get_collection_record("events", "e2", base_dir=data_dir, roots=[])
    # ...and the id they deleted is free again here, as it is on disk.
    create(data_dir, "e2")
    assert on_disk(data_dir) == {"e1": "theirs", "e2": "ours", "e3": "ours"}


def test_turn_taking_between_two_processes_never_loses_a_row(data_dir):
    expected = {}
    for n in range(6):
        create(data_dir, f"ours-{n}")
        expected[f"ours-{n}"] = "ours"
        elsewhere(data_dir, "create", f"theirs-{n}")
        expected[f"theirs-{n}"] = "theirs"
        assert stored(data_dir) == expected
    assert on_disk(data_dir) == expected


def test_this_processs_own_appends_still_never_reparse_the_file(data_dir, monkeypatch):
    """The guard must not cost the path it guards: with no other writer, a
    run of appends derives each cache entry from the last and never folds
    the file again."""
    create(data_dir, "e0")
    assert stored(data_dir) == {"e0": "ours"}
    parses = []
    real = object_records._parse_records_file
    monkeypatch.setattr(object_records, "_parse_records_file",
                        lambda *args, **kwargs: parses.append(1) or real(*args, **kwargs))
    folds_before = object_records._INCREMENTAL_CACHE_FOLDS

    for n in range(1, 40):
        create(data_dir, f"e{n}")
        object_records.update_collection_record(
            "events", f"e{n}", {"value": "edited"}, base_dir=data_dir, roots=[])
    assert len(stored(data_dir)) == 40

    assert parses == []
    assert object_records._INCREMENTAL_CACHE_FOLDS == folds_before
