"""ObjectStateManager.increment: old semantics, exact under concurrency."""
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import object_state

ROOT = Path(__file__).resolve().parents[1]


def test_missing_key_starts_at_zero_and_returns_new_value(tmp_path):
    mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
    assert mgr.increment("count") == 1
    assert mgr.increment("count") == 2
    assert mgr.increment("count", 5) == 7
    assert mgr.increment("count", -3) == 4
    assert mgr.get("count") == 4
    assert object_state.get_object_state("counter", tmp_path)["count"] == 4


def test_float_delta(tmp_path):
    mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
    assert mgr.increment("x", 0.5) == 0.5


def test_non_numeric_value_refused_and_untouched(tmp_path):
    mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
    mgr.set("name", "bob")
    with pytest.raises(TypeError):
        mgr.increment("name")
    with pytest.raises(TypeError):
        mgr.increment("n", "1")
    with pytest.raises(ValueError):
        mgr.increment("bad\tkey")
    assert mgr.get("name") == "bob"


def test_threads_with_separate_managers_get_exact_total(tmp_path):
    threads_n, per = 8, 50

    def work():
        mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
        for _ in range(per):
            mgr.increment("count")

    threads = [threading.Thread(target=work) for _ in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert object_state.get_object_state("counter", tmp_path)["count"] == threads_n * per


def test_increment_not_lost_against_concurrent_set_of_other_keys(tmp_path):
    def inc():
        mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
        for _ in range(60):
            mgr.increment("count")

    def setter():
        mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
        for i in range(60):
            mgr.set("other", i)

    threads = [threading.Thread(target=inc) for _ in range(3)] + [threading.Thread(target=setter)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert object_state.get_object_state("counter", tmp_path)["count"] == 180


def test_processes_get_exact_total(tmp_path):
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import object_state;"
        "m = object_state.ObjectStateManager('counter', base_dir=sys.argv[2]);"
        "[m.increment('count') for _ in range(40)]"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(tmp_path)])
        for _ in range(4)
    ]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    assert object_state.get_object_state("counter", tmp_path)["count"] == 160


def test_update_rereads_under_lock_so_increments_are_not_lost(tmp_path):
    # A manager built BEFORE the increments must not write its stale copy back.
    stale = object_state.ObjectStateManager("counter", base_dir=tmp_path)
    fresh = object_state.ObjectStateManager("counter", base_dir=tmp_path)
    for _ in range(5):
        fresh.increment("count")
    stale.update({"other": 1})
    state = object_state.get_object_state("counter", tmp_path)
    assert state == {"count": 5, "other": 1}


def test_update_and_increment_threads_lose_nothing(tmp_path):
    def inc():
        mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path)
        for _ in range(60):
            mgr.increment("count")

    def updater(n):
        mgr = object_state.ObjectStateManager("counter", base_dir=tmp_path, load=False)
        for i in range(60):
            mgr.update({f"u{n}_{i}": i})

    threads = [threading.Thread(target=inc) for _ in range(3)]
    threads += [threading.Thread(target=updater, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    state = object_state.get_object_state("counter", tmp_path)
    assert state["count"] == 180
    assert sum(1 for k in state if k.startswith("u")) == 120


def test_concurrent_publish_event_keeps_every_event(tmp_path):
    import object_events

    def publish(n):
        for i in range(25):
            object_events.publish_event("test.ping", payload={"n": n, "i": i}, base_dir=tmp_path)

    threads = [threading.Thread(target=publish, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    listed = object_events.list_events(event_type="test.ping", base_dir=tmp_path, limit=1000)
    events = listed.get("events", listed)
    assert len(events) == 100
