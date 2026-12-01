"""``_runtime.load_object``: composition, namespace rule, recursion limit."""
import pytest

import object_runtime_helpers
from runtime_modes import MODES, configure, run_object, write_object

CALLEE = """
def GET(request):
    _state_manager.increment("calls")
    return {"hello": request.get("who", "world"), "calls": _state_manager.get("calls")}
"""


@pytest.mark.parametrize("mode", MODES)
def test_object_calls_object_and_reads_its_state_and_files(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_callee", CALLEE.replace(
        'return {', '_files.put("f.txt", b"callee-file")\n    return {'))
    write_object(root, "tools_caller", """
def GET(request):
    other = _runtime.load_object("tools_callee")
    out = other.execute("GET", {"who": "caller"})
    return {
        "out": out,
        "id": other.object_id,
        "state": other.state_manager.get("calls"),
        "file": other.file_manager.get("f.txt").decode(),
    }
""")
    result = run_object(mode, root, "tools_caller")
    assert result.ok, result.error
    assert result.result == {
        "out": {"hello": "caller", "calls": 1},
        "id": "tools_callee",
        "state": 1,
        "file": "callee-file",
    }


@pytest.mark.parametrize("mode", MODES)
def test_user_object_may_load_own_namespace_and_opted_in_system_objects(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_callee", "USER_CALLABLE = True\n" + CALLEE)
    write_object(root, "u_7_helper", CALLEE)
    write_object(root, "u_7_main", """
def GET(request):
    return {
        "own": _runtime.load_object("u_7_helper").execute("GET", {})["hello"],
        "system": _runtime.load_object("tools_callee").execute("GET", {})["hello"],
    }
""")
    result = run_object(mode, root, "u_7_main")
    assert result.ok, result.error
    assert result.result == {"own": "world", "system": "world"}


ATTACK = """
def GET(request):
    out = {}
    for oid in ("u_8_secret", "u_08_secret", "u_8_nothere"):
        try:
            obj = _runtime.load_object(oid)
            out[oid] = "LOADED"
        except PermissionError:
            out[oid] = "denied"
        except LookupError:
            out[oid] = "notfound"
    for bad in ("../u_8/secret", "/etc/passwd", "u_8_secret.py", 5, None):
        try:
            _runtime.load_object(bad)
            out[repr(bad)] = "LOADED"
        except LookupError:
            out[repr(bad)] = "refused"
    return out
"""


@pytest.mark.parametrize("mode", MODES)
def test_user_object_cannot_load_another_users_object(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_8_secret", "def GET(request):\n    return {'secret': 1}\n")
    write_object(root, "u_7_evil", ATTACK)
    result = run_object(mode, root, "u_7_evil")
    assert result.ok, result.error
    out = result.result
    assert out["u_8_secret"] == "denied"
    assert out["u_08_secret"] == "denied"
    assert out["u_8_nothere"] == "denied"  # fail closed: no existence oracle
    assert all(v == "refused" for k, v in out.items() if k not in ("u_8_secret", "u_08_secret", "u_8_nothere"))


def test_system_object_may_load_user_object(monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_8_data", "def GET(request):\n    return {'v': 8}\n")
    write_object(root, "tools_admin", """
def GET(request):
    return _runtime.load_object("u_8_data").execute("GET", {})
""")
    result = run_object("in_process", root, "tools_admin")
    assert result.ok, result.error
    assert result.result == {"v": 8}


@pytest.mark.parametrize("mode", MODES)
def test_recursion_is_stopped_with_a_clear_error(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_selfie", """
def GET(request):
    return _runtime.load_object("tools_selfie").execute("GET", {})
""")
    write_object(root, "tools_ping", """
def GET(request):
    return _runtime.load_object("tools_pong").execute("GET", {})
""")
    write_object(root, "tools_pong", """
def GET(request):
    return _runtime.load_object("tools_ping").execute("GET", {})
""")
    for object_id in ("tools_selfie", "tools_ping"):
        result = run_object(mode, root, object_id)
        assert not result.ok
        assert "depth limit" in result.error.message
        assert str(object_runtime_helpers.MAX_COMPOSITION_DEPTH) in result.error.message


def test_depth_resets_after_a_failed_chain(monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_selfie", """
def GET(request):
    return _runtime.load_object("tools_selfie").execute("GET", {})
""")
    write_object(root, "tools_ok", "def GET(request):\n    return 1\n")
    assert not run_object("in_process", root, "tools_selfie").ok
    assert run_object("in_process", root, "tools_ok").result == 1


def test_a_bounded_chain_within_the_limit_works(monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_chain", """
def GET(request):
    n = request.get("n", 0)
    if n >= 5:
        return n
    return _runtime.load_object("tools_chain").execute("GET", {"n": n + 1})
""")
    assert run_object("in_process", root, "tools_chain").result == 5


def test_locked_check_may_not_load_objects(monkeypatch, tmp_path):
    import object_records

    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_callee", CALLEE)
    composer = object_runtime_helpers.ObjectComposer("tools_x", tmp_path / "data")
    object_records._LOCK_STATE.in_check = "some_check"
    try:
        with pytest.raises(object_records.LockedCheckWriteError):
            composer.load_object("tools_callee")
    finally:
        object_records._LOCK_STATE.in_check = None
