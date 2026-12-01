"""``_files``: per-object file storage, identical in every execution mode."""
import pytest

import object_files
from object_runtime_helpers import ObjectFileStore
from runtime_modes import MODES, configure, run_object, write_object

CRUD = """
def GET(request):
    out = {}
    _files.put("a.txt", b"hello")
    _files.put("a.txt", b"hello2")          # overwrite is allowed
    out["get"] = _files.get("a.txt").decode()
    out["list"] = [[f["name"], f["size"]] for f in _files.list()]
    out["keys"] = sorted(_files.list()[0])
    out["dir"] = str(_files.files_dir)
    _files.delete("a.txt")
    _files.delete("a.txt")                  # deleting a missing file is silent
    out["after"] = _files.list()
    try:
        _files.get("a.txt")
    except FileNotFoundError:
        out["missing"] = "FileNotFoundError"
    return out
"""


@pytest.mark.parametrize("mode", MODES)
def test_crud_shapes_in_every_mode(mode, monkeypatch, tmp_path):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "basics_filer", CRUD)
    result = run_object(mode, root, "basics_filer")
    assert result.ok, result.error
    out = result.result
    assert out["get"] == "hello2"
    assert out["list"] == [["a.txt", 6]]
    assert out["keys"] == ["modified", "name", "size"]
    assert out["dir"] == str(data_dir / "files" / "basics_filer")
    assert out["after"] == []
    assert out["missing"] == "FileNotFoundError"


BAD_NAMES = ["../x", "a/../../x", "/etc/passwd", "a\x00b", "", "..", "sub/../../x"]

TRAVERSAL = """
BAD = %r
def GET(request):
    out = {}
    for name in BAD:
        for op in ("put", "get", "delete"):
            try:
                if op == "put":
                    _files.put(name, b"x")
                else:
                    getattr(_files, op)(name)
                out[op + repr(name)] = "allowed"
            except ValueError:
                pass
            except FileNotFoundError:
                out[op + repr(name)] = "notfound"
    return out
""" % (BAD_NAMES,)


@pytest.mark.parametrize("mode", MODES)
def test_traversal_names_refused_in_every_mode(mode, monkeypatch, tmp_path):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "basics_evil", TRAVERSAL)
    result = run_object(mode, root, "basics_evil")
    assert result.ok, result.error
    assert result.result == {}, result.result
    assert not (tmp_path / "x").exists() and not (data_dir / "x").exists()


def test_symlink_escape_refused(tmp_path):
    store = ObjectFileStore("basics_sym", tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    (store.files_dir / "link").symlink_to(outside, target_is_directory=True)
    (store.files_dir / "flink").symlink_to(outside / "secret.txt")
    with pytest.raises(ValueError):
        store.get("link/secret.txt")
    with pytest.raises(ValueError):
        store.put("link/new.txt", b"x")
    with pytest.raises(ValueError):
        store.get("flink")
    with pytest.raises(ValueError):
        store.put("flink", b"x")
    assert (outside / "secret.txt").read_bytes() == b"secret"
    assert not (outside / "new.txt").exists()
    assert all(f["name"] not in ("flink", "link/secret.txt") for f in store.list())


def test_size_limit(monkeypatch, tmp_path):
    store = ObjectFileStore("basics_big", tmp_path)
    monkeypatch.setenv("DBBASIC_MAX_OBJECT_FILE_BYTES", "10")
    store.put("ok.bin", b"x" * 10)
    with pytest.raises(ValueError):
        store.put("big.bin", b"x" * 11)
    assert store.exists("ok.bin") and not store.exists("big.bin")
    with pytest.raises(TypeError):
        store.put("s.txt", "text")


def test_files_are_the_http_api_files(tmp_path):
    ObjectFileStore("basics_shared", tmp_path).put("n.txt", b"data")
    data, _ = object_files.read_object_file("basics_shared", "n.txt", tmp_path)
    assert data == b"data"


@pytest.mark.parametrize("mode", MODES)
def test_objects_cannot_see_each_others_files(mode, monkeypatch, tmp_path):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "basics_one", """
def GET(request):
    _files.put("mine.txt", b"one-secret")
    return {"list": [f["name"] for f in _files.list()]}
""")
    write_object(root, "basics_two", """
def GET(request):
    out = {"list": [f["name"] for f in _files.list()]}
    for probe in ("mine.txt", "../basics_one/mine.txt", "../../files/basics_one/mine.txt"):
        try:
            out[probe] = _files.get(probe).decode()
        except (FileNotFoundError, ValueError):
            out[probe] = None
    return out
""")
    assert run_object(mode, root, "basics_one").result == {"list": ["mine.txt"]}
    out = run_object(mode, root, "basics_two").result
    assert out["list"] == []
    assert not any(v for k, v in out.items() if k != "list")
