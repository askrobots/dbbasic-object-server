"""publish_event reads the events file once and rewrites it once, and the rows
it leaves behind are exactly those the old two-step "publish, then prune" left.

The events file sits at its retention cap (1000 rows by default) in steady
state, so every extra parse or rewrite per publish is paid on every write the
server takes. These tests pin the cost, and pin that it did not buy a change in
what is kept."""
import json
import shutil

import pytest

import object_events
import object_ids
import object_state

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def _frozen(monkeypatch):
    monkeypatch.setattr(object_events.time, "time", lambda: float(NOW))
    counter = iter(range(10**6))
    monkeypatch.setattr(object_ids, "new_uuid4", lambda: f"id-{next(counter)}")


def _event_row(manager, event_id, ts):
    manager.set(f"event_{ts}_{event_id}", json.dumps({"id": event_id, "event_type": "t", "timestamp": ts}))


def _seed(data_dir, n=30):
    manager = object_state.ObjectStateManager(object_events.EVENTS_OBJECT_ID, base_dir=data_dir)
    for i in range(n):
        _event_row(manager, f"old{i}", NOW - 5000 - i)
    return manager


def _keys(data_dir):
    return set(object_state.get_object_state(object_events.EVENTS_OBJECT_ID, data_dir))


def test_a_publish_that_prunes_reads_the_file_once_and_writes_it_once(tmp_path, monkeypatch):
    _seed(tmp_path / "data")
    reads, writes = [], []
    real_read, real_write = object_state.get_object_state, object_state._write_object_state
    monkeypatch.setattr(object_state, "get_object_state", lambda *a, **k: (reads.append(1), real_read(*a, **k))[1])
    monkeypatch.setattr(object_state, "_write_object_state", lambda *a, **k: (writes.append(1), real_write(*a, **k))[1])

    object_events.publish_event("record.created", base_dir=tmp_path / "data", keep_count=10)

    assert (len(reads), len(writes)) == (1, 1)
    assert len([k for k in _keys(tmp_path / "data") if k.startswith("event_")]) == 10


@pytest.mark.parametrize("keep_count, keep_seconds", [(5, None), (None, 1000), (8, 4000), (1, 60), (100, None)])
def test_publishing_with_retention_equals_publishing_then_pruning(tmp_path, monkeypatch, keep_count, keep_seconds):
    monkeypatch.setattr(object_ids, "new_uuid4", lambda: "the-new-event")    # same key in both runs
    one_pass, two_step = tmp_path / "one", tmp_path / "two"
    manager = _seed(one_pass)
    # a corrupt row and a subscription that protects one old event
    manager.set("event_corrupt", "{not json")
    manager.set("sub_a", json.dumps({"last_event_id": "old3"}))
    shutil.copytree(one_pass, two_step)

    object_events.publish_event("record.created", base_dir=one_pass, keep_count=keep_count, keep_seconds=keep_seconds)

    object_events.publish_event("record.created", base_dir=two_step)          # no retention: only adds
    object_events.prune_events(base_dir=two_step, keep_count=keep_count, keep_seconds=keep_seconds, now=NOW)

    assert _keys(one_pass) == _keys(two_step)
    assert any(k.endswith("_old3") for k in _keys(one_pass))                   # the protected row survived


def test_publish_without_retention_options_removes_nothing_not_even_corrupt_rows(tmp_path):
    manager = _seed(tmp_path / "data", n=5)
    manager.set("event_corrupt", "{not json")
    before = _keys(tmp_path / "data")

    object_events.publish_event("record.created", base_dir=tmp_path / "data")

    after = _keys(tmp_path / "data")
    assert before < after and len(after) == len(before) + 1


def test_state_manager_update_sets_then_deletes_in_one_write(tmp_path, monkeypatch):
    manager = object_state.ObjectStateManager("basics", base_dir=tmp_path / "data")
    manager.set("keep", "1")
    manager.set("drop_me", "2")
    writes = []
    real_write = object_state._write_object_state
    monkeypatch.setattr(object_state, "_write_object_state", lambda *a, **k: (writes.append(1), real_write(*a, **k))[1])
    seen = {}

    def after_set(state):
        seen.update(state)                      # sees the new key already applied
        return ["drop_me", "never_existed", "drop_me"]

    removed = manager.update({"fresh": "3"}, after_set=after_set)

    assert removed == 1 and len(writes) == 1
    assert seen["fresh"] == "3" and "drop_me" in seen
    assert object_state.get_object_state("basics", tmp_path / "data") == {"keep": 1, "fresh": 3}


def test_state_manager_update_rejects_bad_keys_before_writing_anything(tmp_path):
    manager = object_state.ObjectStateManager("basics", base_dir=tmp_path / "data")
    manager.set("keep", "1")
    with pytest.raises(ValueError):
        manager.update({"fine": "x", "bad\tkey": "y"})
    assert object_state.get_object_state("basics", tmp_path / "data") == {"keep": 1}
