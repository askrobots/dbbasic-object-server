"""collection_records_file refuses exactly the paths it refused before, with two lstats instead of two resolves.

The check is "root/<collection>/records.tsv resolves inside root". With a
validated one-component name only a symlink at the collection directory or
at the records file can make it fail, so the fast path proves "no link
there" and otherwise runs the old resolve check unchanged. Each case here is
compared with that old check, written out as the oracle.
"""

import os
from pathlib import Path

import pytest

import object_collections
import object_records


def old_check(collection: str, base_dir: Path) -> Path:
    """The check as it was: both sides resolved, then compared."""
    root = Path(base_dir) / object_records.COLLECTIONS_DIR
    path = root / collection / object_records.RECORDS_FILE
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise object_collections.InvalidCollectionNameError(collection) from exc
    return path


def outcome(fn, collection, base_dir):
    try:
        return ("ok", fn(collection, base_dir))
    except object_collections.InvalidCollectionNameError:
        return ("refused", None)


def same_as_before(collection, base_dir):
    new = outcome(lambda c, b: object_records.collection_records_file(c, base_dir=b), collection, base_dir)
    assert new == outcome(old_check, collection, base_dir)
    return new[0]


@pytest.fixture
def layout(tmp_path):
    base = tmp_path / "data"
    root = base / "collections"
    (root / "plain").mkdir(parents=True)
    (root / "plain" / "records.tsv").write_text("id\n1\n")
    (root / "empty_dir").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "records.tsv").write_text("id\nsecret\n")
    return base, root, outside


def test_ordinary_present_and_missing_collections_pass(layout):
    base, _, _ = layout
    assert same_as_before("plain", base) == "ok"
    assert same_as_before("empty_dir", base) == "ok"
    assert same_as_before("never_created", base) == "ok"
    assert same_as_before("anything", base / "no_such_data_dir") == "ok"


def test_a_collection_directory_linked_outside_is_refused(layout):
    base, root, outside = layout
    os.symlink(outside, root / "escape")
    assert same_as_before("escape", base) == "refused"


def test_a_records_file_linked_outside_is_refused(layout):
    base, root, outside = layout
    (root / "leaky").mkdir()
    os.symlink(outside / "records.tsv", root / "leaky" / "records.tsv")
    assert same_as_before("leaky", base) == "refused"
    os.symlink(outside / "missing.tsv", root / "empty_dir" / "records.tsv")
    assert same_as_before("empty_dir", base) == "refused", "a dangling link outside too"


def test_links_that_stay_inside_still_pass(layout):
    base, root, _ = layout
    os.symlink(root / "plain", root / "alias")
    assert same_as_before("alias", base) == "ok"
    (root / "inner").mkdir()
    os.symlink(root / "plain" / "records.tsv", root / "inner" / "records.tsv")
    assert same_as_before("inner", base) == "ok"


def test_a_linked_data_directory_is_judged_the_same_on_both_sides(layout, tmp_path):
    base, _, _ = layout
    os.symlink(base, tmp_path / "data_link")
    assert same_as_before("plain", tmp_path / "data_link") == "ok"


def test_a_collection_name_that_is_a_file_takes_the_old_path(layout):
    base, root, _ = layout
    (root / "afile").write_text("not a directory")
    assert same_as_before("afile", base) == "ok"


def test_a_link_made_after_a_pass_is_refused_on_the_next_call(layout):
    """Nothing is remembered between calls."""
    base, root, outside = layout
    (root / "later").mkdir()
    assert same_as_before("later", base) == "ok"
    os.symlink(outside / "records.tsv", root / "later" / "records.tsv")
    assert same_as_before("later", base) == "refused"
    with pytest.raises(object_collections.InvalidCollectionNameError):
        object_records.read_collection_records("later", base_dir=base, roots=[])


def test_invalid_names_are_refused_before_any_lookup(layout):
    base, _, _ = layout
    for name in ("..", ".", "a/b", "", "x" * 65, "a.b"):
        with pytest.raises(object_collections.InvalidCollectionNameError):
            object_records.collection_records_file(name, base_dir=base)
