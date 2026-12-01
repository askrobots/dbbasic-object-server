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
