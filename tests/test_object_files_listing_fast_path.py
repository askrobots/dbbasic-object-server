"""list_object_files answers the same as the per-file check it used to run.

The listing asked every file "is your real path inside this object's files
directory" with three realpath() calls, which made /collections,
/admin/status and /admin/files take seconds on a store of 11,000 files.
Plain files now skip the question; these tests hold the answer to the old
code, kept here as the reference, on trees built to disagree.
"""

import os
from pathlib import Path

import pytest

import object_collections
import object_files


def reference_listing(object_id, base_dir):
    """list_object_files as it was before the fast path, line for line."""
    files_dir = object_files.object_files_dir(object_id, base_dir)
    if not files_dir.exists():
        return []
    if not files_dir.is_dir():
        raise OSError(f"Object files path is not a directory: {files_dir}")

    files = []
    for path in sorted(files_dir.rglob("*")):
        if not path.is_file():
            continue
        relative_name = path.relative_to(files_dir).as_posix()
        try:
            safe_path = object_files._safe_file_path(files_dir, relative_name)
        except object_files.InvalidObjectFilenameError:
            continue
        if path.resolve() != safe_path:
            continue
        files.append(object_files._metadata(files_dir, path).to_dict())
    return files


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def build_awkward_tree(tmp_path):
    """Every case the old check distinguished, under one object."""
    data = tmp_path / "data"
    root = data / "files" / "notes_inbox"
    outside = write(tmp_path / "outside" / "secret.txt", "outside")
    write(root / "top.txt", "1")
    write(root / "a" / "one.txt", "22")
    write(root / "a" / "b" / "c" / "deep.txt", "333")
    write(root / "a" / "odd..name.txt", "dots")
    write(root / "dotted..dir" / "inner.txt", "dots")
    write(root / ".hidden", "h")
    write(root / "empty.txt", "")
    (root / "empty_dir").mkdir()
    os.symlink(root / "a" / "one.txt", root / "link_inside.txt")
    os.symlink(outside, root / "link_outside.txt")
    os.symlink(root / "missing.txt", root / "link_dangling.txt")
    os.symlink(root / "a", root / "dir_link_inside")
    os.symlink(outside.parent, root / "dir_link_outside")
    os.symlink(outside.parent, root / "a" / "nested_link_outside")
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "a" / "pipe")
    return data


def test_awkward_tree_lists_exactly_as_before(tmp_path):
    data = build_awkward_tree(tmp_path)

    listed = object_files.list_object_files("notes_inbox", base_dir=data)

    assert listed == reference_listing("notes_inbox", data)
    names = [item["name"] for item in listed]
    assert "top.txt" in names and "a/b/c/deep.txt" in names
    assert not any("outside" in name for name in names)
    assert "a/odd..name.txt" not in names


def test_files_directory_that_is_a_symlink_lists_as_before(tmp_path):
    data = tmp_path / "data"
    real = tmp_path / "elsewhere"
    write(real / "one.txt", "1")
    write(real / "sub" / "two.txt", "22")
    (data / "files").mkdir(parents=True)
    os.symlink(real, data / "files" / "notes_inbox")

    listed = object_files.list_object_files("notes_inbox", base_dir=data)

    assert listed == reference_listing("notes_inbox", data)
    assert [item["name"] for item in listed] == ["one.txt", "sub/two.txt"]


def test_relative_base_dir_lists_as_before(tmp_path, monkeypatch):
    build_awkward_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert object_files.list_object_files("notes_inbox", base_dir="data") == reference_listing(
        "notes_inbox", "data")


def test_missing_and_non_directory_answers_are_unchanged(tmp_path):
    data = tmp_path / "data"
    assert object_files.list_object_files("notes_inbox", base_dir=data) == []
    write(data / "files" / "notes_inbox", "a file, not a directory")
    with pytest.raises(OSError):
        object_files.list_object_files("notes_inbox", base_dir=data)


def build_many(tmp_path, per_object=400):
    data = tmp_path / "data"
    objects = tmp_path / "objects"
    for object_id in ("notes_inbox", "notes_archive", "photos_album"):
        group, name = object_id.split("_", 1)
        write(objects / group / f"{name}.py", "def GET(request):\n    return {}\n")
        for index in range(per_object):
            write(data / "files" / object_id / f"d{index % 7}" / f"f{index:04d}.txt",
                  "x" * (index % 13))
    return data, objects


def test_all_files_and_collection_counts_are_identical(tmp_path, monkeypatch):
    data, objects = build_many(tmp_path)
    os.symlink(tmp_path / "objects", data / "files" / "notes_inbox" / "escape")

    listed = object_files.list_all_object_files(data)
    expected = []
    for object_id in ("notes_archive", "notes_inbox", "photos_album"):
        expected.extend({"object_id": object_id, **item}
                        for item in reference_listing(object_id, data))
    expected.sort(key=lambda item: (-float(item["modified"]), item["object_id"], item["name"]))
    assert listed == expected
    assert len(listed) == 1200

    collections = {
        item["name"]: item
        for item in object_collections.list_collections(base_dir=data, roots=[objects])
    }
    assert collections["notes"]["file_count"] == 800
    assert collections["photos"]["file_count"] == 400


def test_plain_files_are_not_resolved_one_by_one(tmp_path, monkeypatch):
    data, _ = build_many(tmp_path, per_object=50)
    calls = []
    real_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        calls.append(self)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)

    listed = object_files.list_object_files("notes_inbox", base_dir=data)

    assert len(listed) == 50
    assert calls == []
