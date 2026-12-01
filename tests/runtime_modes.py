"""Run one object method in each execution mode: in-process, warm pool, spawn."""
import asyncio

import object_execution
import object_worker_pool
from object_execution import ObjectExecutionRequest
from python_object_runtime import PythonObjectRuntime

MODES = ["in_process", "pool", "spawn"]


def configure(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    root = tmp_path / "objects"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.delenv("DBBASIC_OVERRIDES_DIR", raising=False)
    monkeypatch.delenv("DBBASIC_MAX_OBJECT_FILE_BYTES", raising=False)
    return data_dir, root


def write_object(root, object_id, source):
    """Write an object source where resolve_object_id will find it."""
    if object_id.startswith("u_"):
        _, uid, name = object_id.split("_", 2)
        path = root / "users" / uid / f"{name}.py"
    else:
        category, _, name = object_id.partition("_")
        path = root / category / f"{name}.py" if name else root / f"{object_id}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


def run_object(mode, root, object_id, method="GET", payload=None):
    """Return the ObjectExecutionResult for one call in the given mode."""
    request = ObjectExecutionRequest(object_id, method=method, payload=payload or {})
    if mode == "in_process":
        return object_execution.execute_object(PythonObjectRuntime(), request, [root])
    if mode == "spawn":
        return object_execution.execute_python_object_subprocess(
            request, [root], timeout_seconds=60
        )

    async def scenario():
        pool = object_worker_pool.WorkerPool(size=1)
        try:
            return await pool.execute(request, timeout_seconds=60, roots=[root])
        finally:
            await pool.shutdown()

    return asyncio.run(scenario())
