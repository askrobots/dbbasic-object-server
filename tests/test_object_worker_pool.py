import asyncio
import time
from pathlib import Path

import pytest

import object_execution
import object_worker_pool
from object_execution import ObjectExecutionRequest


def write_object(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


# ---------------------------------------------------------------------------
# Round-trip parity with execute_python_object_subprocess
# ---------------------------------------------------------------------------


def test_pool_execute_returns_success_result(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "worker.py",
        "def GET(request):\n    return {'value': request['value']}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(
                ObjectExecutionRequest("basics_worker", payload={"value": 7}),
                timeout_seconds=5,
                roots=[root],
            )
        finally:
            await pool.shutdown()

    result = asyncio.run(scenario())

    assert result.ok
    assert result.object_id == "basics_worker"
    assert result.method == "GET"
    assert result.path == root / "basics" / "worker.py"
    assert result.result == {"value": 7}
    assert result.error is None
    assert result.started_at.endswith("Z")
    assert result.finished_at.endswith("Z")


def test_pool_execute_matches_subprocess_success_shape(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "worker.py",
        "def GET(request):\n    return {'value': request['value']}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(
                ObjectExecutionRequest("basics_worker", payload={"value": 7}),
                timeout_seconds=5,
                roots=[root],
            )
        finally:
            await pool.shutdown()

    pool_result = asyncio.run(scenario())
    subprocess_result = object_execution.execute_python_object_subprocess(
        ObjectExecutionRequest("basics_worker", payload={"value": 7}),
        roots=[root],
        timeout_seconds=5,
    )

    assert pool_result.ok == subprocess_result.ok
    assert pool_result.result == subprocess_result.result
    assert pool_result.object_id == subprocess_result.object_id
    assert pool_result.method == subprocess_result.method
    assert pool_result.path == subprocess_result.path


def test_pool_execute_object_raises_preserves_error_type_and_message(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "boom.py",
        "def GET(request):\n    raise ValueError('kaboom')\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(
                ObjectExecutionRequest("basics_boom"),
                timeout_seconds=5,
                roots=[root],
            )
        finally:
            await pool.shutdown()

    result = asyncio.run(scenario())

    assert not result.ok
    assert result.error is not None
    # PythonObject.execute wraps the underlying exception in
    # ObjectMethodExecutionError -- same behavior as the in-process and
    # spawn-per-request paths, so match that shape here too.
    assert result.error.type == "ObjectMethodExecutionError"
    assert "kaboom" in result.error.message
    assert "ValueError" in result.error.message


def test_pool_execute_missing_method_returns_method_not_supported(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "readonly.py",
        "def GET(request):\n    return {'ok': True}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(
                ObjectExecutionRequest("basics_readonly", method="POST"),
                timeout_seconds=5,
                roots=[root],
            )
        finally:
            await pool.shutdown()

    result = asyncio.run(scenario())

    assert not result.ok
    assert result.error is not None
    assert result.error.type == "MethodNotSupportedError"
    assert "POST" in result.error.message


# ---------------------------------------------------------------------------
# Live edit: same warm worker must observe source rewrites between requests
# ---------------------------------------------------------------------------


def test_pool_live_edit_same_worker_sees_new_source(tmp_path):
    root = tmp_path / "objects"
    source = write_object(
        root / "basics" / "live.py",
        "def GET(request):\n    return {'version': 1}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)  # single worker: guarantees same process
        try:
            first = await pool.execute(
                ObjectExecutionRequest("basics_live"),
                timeout_seconds=5,
                roots=[root],
            )
            source.write_text("def GET(request):\n    return {'version': 2}\n")
            second = await pool.execute(
                ObjectExecutionRequest("basics_live"),
                timeout_seconds=5,
                roots=[root],
            )
            return first, second
        finally:
            await pool.shutdown()

    first, second = asyncio.run(scenario())

    assert first.ok and first.result == {"version": 1}
    assert second.ok and second.result == {"version": 2}


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------


def test_pool_execute_timeout_matches_subprocess_error_shape(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "slow.py",
        "import time\n\ndef GET(request):\n    time.sleep(5)\n    return {'ok': True}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            timed_out = await pool.execute(
                ObjectExecutionRequest("basics_slow"),
                timeout_seconds=0.5,
                roots=[root],
            )
            # Pool should self-heal: a fresh request on the same pool works.
            write_object(
                root / "basics" / "fast.py",
                "def GET(request):\n    return {'ok': True}\n",
            )
            recovered = await pool.execute(
                ObjectExecutionRequest("basics_fast"),
                timeout_seconds=5,
                roots=[root],
            )
            return timed_out, recovered
        finally:
            await pool.shutdown()

    timed_out, recovered = asyncio.run(scenario())

    assert not timed_out.ok
    assert timed_out.error is not None
    assert timed_out.error.type == object_execution.TIMEOUT_ERROR_TYPE
    assert timed_out.error.message == "GET timed out for object basics_slow after 0.5 seconds"

    assert recovered.ok
    assert recovered.result == {"ok": True}


# ---------------------------------------------------------------------------
# Crash
# ---------------------------------------------------------------------------


def test_pool_execute_worker_crash_self_heals(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "crash.py",
        "import os\n\ndef GET(request):\n    os._exit(1)\n",
    )
    write_object(
        root / "basics" / "fine.py",
        "def GET(request):\n    return {'fine': True}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            crashed = await pool.execute(
                ObjectExecutionRequest("basics_crash"),
                timeout_seconds=5,
                roots=[root],
            )
            recovered = await pool.execute(
                ObjectExecutionRequest("basics_fine"),
                timeout_seconds=5,
                roots=[root],
            )
            return crashed, recovered
        finally:
            await pool.shutdown()

    crashed, recovered = asyncio.run(scenario())

    assert not crashed.ok
    assert crashed.error is not None
    assert crashed.error.type == object_execution.WORKER_ERROR_TYPE
    assert "exit code" in crashed.error.message

    assert recovered.ok
    assert recovered.result == {"fine": True}


# ---------------------------------------------------------------------------
# Concurrency: loop must not serialize concurrent executions
#
# These measure OVERLAP directly rather than inferring it from wall clock.
# The first version asserted a total elapsed time 0.02s below the
# fully-serialized floor, which is not a test of concurrency so much as a
# test of how busy the machine is. The second had each execution sleep 0.3 s
# and record its interval: on a slower CPU under load the pool's second
# worker took longer than 0.3 s to start, the first execution had finished
# by then, and the test failed with the pool working perfectly.
#
# Now the executions meet: each marks itself in flight and arrived, then
# waits until two have arrived, noting the most it ever saw in flight at
# once (from one directory listing). The first to arrive leaves only on a
# listing that counts the second's arrival, and the second marks itself in
# flight before arriving, so that listing shows both in flight: they were
# running at the same moment, however long a worker took to start. (The meeting place travels in
# the request, not the environment: a worker may come from a warm parent
# started for an earlier test, with that test's environment.) A pool that serialised them
# would leave the first waiting alone until its deadline (20 s, far past
# any start-up time; only a failing run waits for it) and it would report 1.
# ---------------------------------------------------------------------------

_OVERLAP_OBJECT = """
import os
import time


def GET(request):
    meet = request["meet"]
    me = f"{os.getpid()}-{time.time_ns()}"
    # "in-" first: whoever counts this arrival also sees it in flight.
    open(os.path.join(meet, "in-" + me), "w").close()        # in flight now
    open(os.path.join(meet, "seen-" + me), "w").close()      # arrivals, kept
    peak = 0
    deadline = time.time() + 20
    while True:
        names = os.listdir(meet)
        peak = max(peak, sum(n.startswith("in-") for n in names))
        if sum(n.startswith("seen-") for n in names) >= 2 or time.time() > deadline:
            break
        time.sleep(0.01)
    os.remove(os.path.join(meet, "in-" + me))
    return {"peak": peak}
"""


def _overlap_requests(tmp_path, monkeypatch, count):
    root = tmp_path / "objects"
    meet = tmp_path / "meet"
    meet.mkdir()
    write_object(root / "basics" / "sleepy.py", _OVERLAP_OBJECT)

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=2)
        try:
            return await asyncio.gather(*[
                pool.execute(
                    ObjectExecutionRequest("basics_sleepy", payload={"meet": str(meet)}),
                    timeout_seconds=60,     # past the 20 s deadline: a lonely wait fails as "peak 1", not a timeout
                    roots=[root],
                )
                for _ in range(count)
            ])
        finally:
            await pool.shutdown()

    return asyncio.run(scenario())


def test_pool_size_two_runs_two_requests_concurrently(tmp_path, monkeypatch):
    results = _overlap_requests(tmp_path, monkeypatch, 2)

    assert all(r.ok for r in results), [r.error for r in results]
    peaks = [r.result["peak"] for r in results]
    assert max(peaks) == 2, f"the two requests never overlapped: {peaks}"


def test_pool_three_requests_through_size_two_pool_all_complete(tmp_path, monkeypatch):
    results = _overlap_requests(tmp_path, monkeypatch, 3)

    assert all(r.ok for r in results), [r.error for r in results]
    assert len(results) == 3
    peaks = [r.result["peak"] for r in results]
    # Two ran at the same moment (they met), and none ever saw three in
    # flight: the pool is size two, so the third waited for a worker.
    assert max(peaks) == 2, peaks


# ---------------------------------------------------------------------------
# Object-not-found parity
# ---------------------------------------------------------------------------


def test_pool_execute_missing_object_returns_not_found(tmp_path):
    root = tmp_path / "objects"
    root.mkdir(parents=True, exist_ok=True)

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(
                ObjectExecutionRequest("basics_missing"),
                timeout_seconds=5,
                roots=[root],
            )
        finally:
            await pool.shutdown()

    result = asyncio.run(scenario())

    assert not result.ok
    assert result.error is not None
    assert result.error.type == "ObjectNotFoundError"


def test_worker_pool_rejects_nonpositive_size():
    with pytest.raises(ValueError):
        object_worker_pool.WorkerPool(size=0)
    with pytest.raises(ValueError):
        object_worker_pool.WorkerPool(size=-1)


# ---------------------------------------------------------------------------
# The pool never shrinks: 2026-10-24 two requests with bytes in the payload
# raised out of execute() holding both workers, and every request after
# that waited on the empty queue forever (dbbasic.com down for two days).
# ---------------------------------------------------------------------------


def test_pool_unencodable_payload_errors_and_keeps_the_worker(tmp_path):
    root = tmp_path / "objects"
    write_object(
        root / "basics" / "fine.py",
        "def GET(request):\n    return {'fine': True}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            results = []
            for _ in range(3):
                results.append(
                    await pool.execute(
                        ObjectExecutionRequest("basics_fine", payload={"blob": b"\x00\x01"}),
                        timeout_seconds=5,
                        roots=[root],
                    )
                )
            recovered = await asyncio.wait_for(
                pool.execute(
                    ObjectExecutionRequest("basics_fine"),
                    timeout_seconds=5,
                    roots=[root],
                ),
                timeout=10,
            )
            return results, recovered
        finally:
            await pool.shutdown()

    results, recovered = asyncio.run(scenario())

    for result in results:
        assert not result.ok
        assert result.error.type == object_execution.WORKER_ERROR_TYPE
        assert "TypeError" in result.error.message
    assert recovered.ok
    assert recovered.result == {"fine": True}


# An object that stays busy until the test releases it (or 60 s pass: only a
# failing run waits that long). The test, not a fixed sleep, decides how
# long the worker is busy, so a slow start on a loaded machine cannot make
# the busy call finish or time out first.
_HELD_OBJECT = """
import os
import time


def GET(request):
    release = request["release"]
    deadline = time.time() + 60
    while not os.path.exists(release) and time.time() < deadline:
        time.sleep(0.01)
    return {'slow': True}
"""


def test_pool_waiting_for_a_busy_worker_times_out(tmp_path):
    root = tmp_path / "objects"
    release = tmp_path / "release"
    write_object(root / "basics" / "slow.py", _HELD_OBJECT)

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            slow = asyncio.ensure_future(
                pool.execute(
                    ObjectExecutionRequest("basics_slow", payload={"release": str(release)}),
                    timeout_seconds=120,
                    roots=[root],
                )
            )
            await asyncio.sleep(0.2)
            started = time.perf_counter()
            waited = await pool.execute(
                ObjectExecutionRequest("basics_slow", payload={"release": str(release)}),
                timeout_seconds=0.3,
                roots=[root],
            )
            elapsed = time.perf_counter() - started
            # Only now let the busy call finish; it was busy for the whole wait.
            release.touch()
            return await slow, waited, elapsed
        finally:
            release.touch()
            await pool.shutdown()

    slow, waited, elapsed = asyncio.run(scenario())

    assert slow.ok
    assert not waited.ok
    assert waited.error.type == object_execution.TIMEOUT_ERROR_TYPE
    assert "No object worker came free" in waited.error.message
    # The waiter gives up at its own 0.3 s. The busy worker is held until the
    # test releases it, after this call returned, so it cannot free sooner;
    # the bound only has to catch a waiter that waits on the busy request
    # (here: until the 60 s release deadline), and is generous for load.
    assert elapsed < 20.0


def test_pool_cancelled_request_gives_the_slot_back(tmp_path):
    root = tmp_path / "objects"
    release = tmp_path / "release"
    write_object(root / "basics" / "slow.py", _HELD_OBJECT)
    write_object(
        root / "basics" / "fine.py",
        "def GET(request):\n    return {'fine': True}\n",
    )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            slow = asyncio.ensure_future(
                pool.execute(
                    ObjectExecutionRequest("basics_slow", payload={"release": str(release)}),
                    timeout_seconds=120,
                    roots=[root],
                )
            )
            await asyncio.sleep(0.3)
            slow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await slow
            return await asyncio.wait_for(
                pool.execute(ObjectExecutionRequest("basics_fine"), timeout_seconds=5, roots=[root]),
                timeout=10,
            )
        finally:
            release.touch()
            await pool.shutdown()

    recovered = asyncio.run(scenario())

    assert recovered.ok
    assert recovered.result == {"fine": True}
