"""An object that returns a value JSON cannot hold gets an error that says so.

With warm workers (DBBASIC_WORKER_POOL_SIZE) the worker died encoding its
reply: 500 "Object worker exited without a result (exit code 0)" and nothing
in the log.
"""

from __future__ import annotations

import pytest

import object_server
import object_worker_pool
from tests.test_object_server import TEST_ADMIN_TOKEN, auth_headers, request as http


# pooled: the worker encodes its reply as JSON. spawned (a timeout, no pool)
# and in_process (the default here): the value reaches the server whole and
# the server's own JSON answer could not hold it -- an unhandled TypeError.
@pytest.fixture(params=["pooled", "spawned", "in_process"])
def box(tmp_path, monkeypatch, request):
    root = tmp_path / "objects"
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TEST_ADMIN_TOKEN)
    monkeypatch.delenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, raising=False)
    monkeypatch.delenv(object_worker_pool.WORKER_POOL_SIZE_ENV, raising=False)
    if request.param != "in_process":
        monkeypatch.setenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, "10")
    if request.param == "pooled":
        monkeypatch.setenv(object_worker_pool.WORKER_POOL_SIZE_ENV, "1")
    monkeypatch.delenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, raising=False)
    (root / "demo").mkdir(parents=True)
    return root


def _run(box, name, source):
    (box / "demo" / f"{name}.py").write_text(source)
    return http(f"/objects/demo_{name}", headers=auth_headers())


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


def test_a_bytes_body_with_a_content_type_is_still_served(box, request):
    """What is accepted has not changed: this never went through JSON."""
    if request.node.callspec.params["box"] == "pooled":
        pytest.skip("bytes cannot cross the pool's JSON wire (unchanged)")
    from tests.test_object_server import raw_request

    (box / "demo" / "img.py").write_text(
        'def GET(request):\n    return {"content_type": "image/png", "body": b"\\x89PNG"}\n'
    )
    status, _, body = raw_request("/objects/demo_img", headers=auth_headers())
    assert status == 200 and body == b"\x89PNG"


@pytest.mark.parametrize(
    "returned, said",
    [
        # Bytes cross the sandbox wire; the server's JSON answer names them.
        ('{"body": b"\\x89PNG"}', "Execution failed: object returned a value that is not JSON: bytes at body"),
        # The sandbox worker already refuses a set with its own message.
        ('{"tags": {"a"}}', "Execution failed: Object result can't be returned: "
                            "Object of type set is not JSON serializable"),
    ],
)
def test_a_sandboxed_user_object(tmp_path, monkeypatch, returned, said):
    root = tmp_path / "objects"
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TEST_ADMIN_TOKEN)
    (root / "users" / "1").mkdir(parents=True)
    (root / "users" / "1" / "bad.py").write_text(f"def GET(request):\n    return {returned}\n")
    status, _, payload = http("/objects/u_1_bad", headers=auth_headers())
    assert status == 500, payload
    assert payload["error"] == said, payload
