"""An object that returns a value JSON cannot hold gets an error that says so.

With warm workers (DBBASIC_WORKER_POOL_SIZE) the worker died encoding its
reply: 500 "Object worker exited without a result (exit code 0)" and nothing
in the log.
"""

from __future__ import annotations

import pytest

import object_server
import object_worker_pool
from tests.test_object_server import TEST_ADMIN_TOKEN, auth_headers, request


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, "10")
    monkeypatch.setenv(object_worker_pool.WORKER_POOL_SIZE_ENV, "1")
    monkeypatch.delenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, raising=False)
    (root / "demo").mkdir(parents=True)
    return root


def _run(box, name, source):
    (box / "demo" / f"{name}.py").write_text(source)
    return request(f"/objects/demo_{name}", headers=auth_headers())


@pytest.mark.parametrize(
    "returned, said",
    [
        ('{"body": b"\\x89PNG-secret-bytes"}', "bytes at body"),
        ('{"rows": [{"id": 1}, {"tags": {"a-secret-tag"}}]}', "set at rows[1].tags"),
        ('{"a", "b"}', "set at the top level"),
        ('{"k": {("x", 1): "v"}}', "tuple key at k"),
    ],
)
def test_the_error_names_the_type_and_where(box, capfd, returned, said):
    status, _, payload = _run(box, "bad", f"def GET(request):\n    return {returned}\n")
    assert status == 500, payload
    assert payload["error"] == f"Execution failed: object returned a value that is not JSON: {said}", payload
    assert "exited without a result" not in str(payload)
    # One log line: the object id and the type, never the value.
    lines = [line for line in capfd.readouterr().err.splitlines() if "not JSON" in line]
    assert len(lines) == 1, lines
    assert "'demo_bad'" in lines[0] and said.split()[0] in lines[0]
    assert "secret" not in lines[0] and "secret" not in str(payload)


def test_a_value_that_refers_to_itself_is_an_error_too(box):
    status, _, payload = _run(
        box, "loop", "def GET(request):\n    d = {}\n    d['self'] = d\n    return d\n"
    )
    assert status == 500, payload
    assert "object returned a value that is not JSON" in payload["error"], payload


def test_the_worker_survives_and_good_values_still_work(box):
    assert _run(box, "bad", 'def GET(request):\n    return {"body": b"x"}\n')[0] == 500
    status, _, payload = _run(
        box, "good", 'def GET(request):\n    return {"n": 1, "items": [1, "two", None], 3: "int key"}\n'
    )
    assert status == 200, payload
    assert payload == {"n": 1, "items": [1, "two", None], "3": "int key"}
