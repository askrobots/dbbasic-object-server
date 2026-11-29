"""A cached schema is served only while its file still has the stat it was read under.

get_schema is called 50 times per list and 120-340 times per write. A hit
used to cost four Path.resolve() calls and three stats; it is now one dict
lookup and one lstat. What these tests hold is the other side of that trade:
whoever changes a schema file (the API, the package installer, another
worker, an operator's editor, a restore), and however little the change
shows in the file's size or mtime, the very next call returns what is on
disk. The oracle is a fresh parse of the file.
"""

import json
import os
import random
import threading
import time
from pathlib import Path

import pytest

import object_packages
import object_records
import object_schemas


def settle() -> None:
    """Wait until a schema read now may be kept (_SCHEMA_CACHE_RACY_NS)."""
    time.sleep(object_schemas._SCHEMA_CACHE_RACY_NS / 1e9 + 0.03)


def text_for(*names: str, **extra) -> str:
    return json.dumps({"fields": [{"name": name} for name in names], **extra})


def write_schema(data_dir: Path, name: str, text: str) -> Path:
    path = data_dir / "schemas" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def field_names(data_dir, name: str = "invoices") -> list[str]:
    return [f["name"] for f in object_schemas.get_schema(name, base_dir=data_dir, roots=[])["fields"]]


def fresh(data_dir: Path, name: str = "invoices") -> dict:
    """What an uncached read returns."""
    payload = json.loads((data_dir / "schemas" / f"{name}.json").read_text())
    return object_schemas.normalize_schema(name, payload)


@pytest.fixture
def parses(monkeypatch):
    """Counts schema files actually parsed."""
    calls = []
    real = object_schemas._normalize_schema

    def counting(schema, payload, *, source):
        calls.append(schema)
        return real(schema, payload, source=source)

    monkeypatch.setattr(object_schemas, "_normalize_schema", counting)
    return calls


@pytest.fixture
def data_dir(tmp_path):
    data_dir = tmp_path / "data"
    write_schema(data_dir, "invoices", text_for("id", "total"))
    return data_dir


def test_a_settled_schema_is_parsed_once_and_a_hit_never_resolves_a_path(data_dir, parses, monkeypatch):
    """The 71 us were path resolution on an already-validated name. If a
    hit goes back through _schema_path this fails."""
    settle()
    first = object_schemas.get_schema("invoices", base_dir=data_dir, roots=[])
    assert parses == ["invoices"]

    def no_path_checks(*args, **kwargs):
        raise AssertionError("a cache hit must not rebuild or resolve the schema path")

    monkeypatch.setattr(object_schemas, "_schema_path", no_path_checks)
    monkeypatch.setattr(Path, "resolve", no_path_checks)
    for _ in range(3):
        assert object_schemas.get_schema("invoices", base_dir=data_dir, roots=[]) is first
        assert object_schemas.get_schema("invoices", base_dir=str(data_dir), roots=[]) is first
        assert object_schemas._load_manual_schema("invoices", base_dir=data_dir) is first
    assert parses == ["invoices"]


def test_each_spelling_of_the_data_directory_sees_the_same_change(data_dir, parses):
    settle()
    assert field_names(data_dir) == field_names(str(data_dir)) == ["id", "total"]
    assert field_names(data_dir) == field_names(str(data_dir)) == ["id", "total"]
    write_schema(data_dir, "invoices", text_for("id", "total", "paid"))
    assert field_names(data_dir) == field_names(str(data_dir)) == ["id", "total", "paid"]


def test_a_same_size_edit_in_the_same_instant_is_seen(data_dir):
    """The edit an operator makes by hand: one word for another of the same
    length, written in place, twice in a row. Size never changes, and on a
    filesystem with coarse timestamps neither does mtime between the two
    writes, so a schema read inside that window must not be kept."""
    settle()
    assert field_names(data_dir) == ["id", "total"]
    path = data_dir / "schemas" / "invoices.json"
    path.write_text(text_for("id", "tolls"))
    assert field_names(data_dir) == ["id", "tolls"]
    path.write_text(text_for("id", "taxes"))
    assert field_names(data_dir) == ["id", "taxes"]
    path.write_text(text_for("id", "total"))
    assert field_names(data_dir) == ["id", "total"]


def test_a_schema_read_moments_after_it_was_written_is_not_kept(data_dir, parses):
    settle()
    field_names(data_dir)
    write_schema(data_dir, "invoices", text_for("id", "total", "paid"))
    before = len(parses)
    field_names(data_dir)
    field_names(data_dir)
    assert len(parses) == before + 2, "inside the racy window every read parses"
    settle()
    field_names(data_dir)
    field_names(data_dir)
    assert len(parses) == before + 3, "once the file has settled one parse is kept"


def test_an_atomic_replace_that_keeps_size_and_mtime_is_seen(data_dir):
    """A restore puts a different file in place and sets its mtime to what
    it was. (mtime, size) says nothing happened; inode and ctime differ.
    The rollup-parents index is built from these schemas, so it has to
    follow too."""
    write_schema(data_dir, "lines", text_for("id", "parent_id"))
    rollup = {"name": "line_count", "type": "computed",
              "rollup": {"collection": "lines", "fk_field": "parent_id", "op": "count"}}
    path = write_schema(data_dir, "invoices", json.dumps({"fields": [{"name": "id"}, rollup]}))
    settle()
    before = os.stat(path)
    assert field_names(data_dir) == ["id", "line_count"]
    assert [n for n, _ in object_records._rollup_parents_for_source("lines", base_dir=data_dir, roots=[])] == ["invoices"]

    replacement = path.with_name("invoices.json.restored")
    replacement.write_text(path.read_text().replace('"collection": "lines"', '"collection": "notes"'))
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, path)
    after = os.stat(path)
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)

    assert object_schemas.get_schema("invoices", base_dir=data_dir, roots=[]) == fresh(data_dir)
    assert object_records._rollup_parents_for_source("lines", base_dir=data_dir, roots=[]) == []


def test_an_in_place_edit_whose_mtime_is_set_back_is_seen(data_dir):
    """`touch -r`, or an editor that preserves times: ctime cannot be set."""
    settle()
    path = data_dir / "schemas" / "invoices.json"
    before = os.stat(path)
    assert field_names(data_dir) == ["id", "total"]
    path.write_text(text_for("id", "tolls"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert field_names(data_dir) == ["id", "tolls"]


def test_a_schema_replaced_through_the_api_is_seen(data_dir):
    settle()
    assert field_names(data_dir) == ["id", "total"]
    object_schemas.replace_schema("invoices", json.loads(text_for("id", "total", "paid")), base_dir=data_dir)
    assert field_names(data_dir) == ["id", "total", "paid"]
    assert field_names(str(data_dir)) == ["id", "total", "paid"]
    object_schemas.replace_schema("invoices", json.loads(text_for("id")), base_dir=str(data_dir))
    assert field_names(data_dir) == ["id"]


def test_a_schema_deleted_and_recreated_is_seen(data_dir):
    settle()
    assert field_names(data_dir) == ["id", "total"]
    path = data_dir / "schemas" / "invoices.json"
    path.unlink()
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("invoices", base_dir=data_dir, roots=[])
    write_schema(data_dir, "invoices", text_for("id", "amount"))
    assert field_names(data_dir) == ["id", "amount"]


def test_installing_and_upgrading_a_package_schema_is_seen(tmp_path):
    data_dir = tmp_path / "data"
    package_dir = tmp_path / "packages" / "app-pallets"
    (package_dir / "schemas").mkdir(parents=True)

    def ship(version: str, *names: str) -> None:
        (package_dir / object_packages.MANIFEST_FILE).write_text(json.dumps({
            "id": "app-pallets", "name": "Pallets", "version": version,
            "schemas": [{"collection": "pallets", "path": "schemas/pallets.json"}],
        }))
        (package_dir / "schemas" / "pallets.json").write_text(text_for(*names))
        object_packages.install_package(
            "app-pallets", root=tmp_path / "packages", base_dir=data_dir,
            object_roots=[tmp_path / "objects"], allow_replace=True,
        )

    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("pallets", base_dir=data_dir, roots=[])
    ship("0.1.0", "id", "label")
    assert field_names(data_dir, "pallets") == ["id", "label"]
    settle()
    assert field_names(data_dir, "pallets") == ["id", "label"]
    ship("0.2.0", "id", "label", "weight")
    assert field_names(data_dir, "pallets") == ["id", "label", "weight"]
    # the package's schema taken out by hand, as removing the package would
    (data_dir / "schemas" / "pallets.json").unlink()
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("pallets", base_dir=data_dir, roots=[])


def test_a_schema_file_that_stops_parsing_raises_every_time_and_recovers(data_dir):
    """An error is never remembered, and a good schema is never served
    once the file under it is no longer that schema."""
    settle()
    assert field_names(data_dir) == ["id", "total"]
    path = data_dir / "schemas" / "invoices.json"
    path.write_text("{ not json")
    settle()
    for _ in range(3):
        with pytest.raises(ValueError, match="invalid JSON"):
            object_schemas.get_schema("invoices", base_dir=data_dir, roots=[])
    path.write_text(json.dumps({"fields": "not a list"}))
    for _ in range(2):
        with pytest.raises(ValueError):
            object_schemas.get_schema("invoices", base_dir=data_dir, roots=[])
    path.write_text(text_for("id", "total"))
    assert field_names(data_dir) == ["id", "total"]


def test_a_schema_file_replaced_by_a_link_out_of_the_directory_is_refused(data_dir, tmp_path):
    """The path-safety check the fast path skips must still bite the moment
    the file stops being a plain file inside the schemas directory."""
    settle()
    assert field_names(data_dir) == ["id", "total"]
    outside = tmp_path / "outside.json"
    outside.write_text(text_for("id", "secret"))
    path = data_dir / "schemas" / "invoices.json"
    path.unlink()
    os.symlink(outside, path)
    for _ in range(2):
        with pytest.raises(object_schemas.InvalidSchemaNameError, match="escapes"):
            object_schemas.get_schema("invoices", base_dir=data_dir, roots=[])


def test_a_linked_schema_file_is_read_every_time(data_dir, parses):
    """A link's target can change without the link changing, so nothing
    read through one is kept."""
    target = data_dir / "schemas" / "shared-definition.data"
    target.write_text(text_for("id", "one"))
    os.symlink(target, data_dir / "schemas" / "linked.json")
    settle()
    assert field_names(data_dir, "linked") == ["id", "one"]
    assert field_names(data_dir, "linked") == ["id", "one"]
    assert parses.count("linked") == 2
    target.write_text(text_for("id", "two"))
    assert field_names(data_dir, "linked") == ["id", "two"]


def test_a_relative_data_directory_follows_the_working_directory(tmp_path, monkeypatch):
    """The default base_dir is the relative path "data"."""
    write_schema(tmp_path / "a" / "data", "invoices", text_for("id", "in_a"))
    write_schema(tmp_path / "b" / "data", "invoices", text_for("id", "in_b"))
    settle()
    monkeypatch.chdir(tmp_path / "a")
    assert field_names("data") == ["id", "in_a"]
    assert field_names("data") == ["id", "in_a"]
    monkeypatch.chdir(tmp_path / "b")
    assert field_names("data") == ["id", "in_b"]


def test_the_listings_follow_a_schema_edited_by_hand(data_dir):
    settle()
    assert object_schemas.list_append_storage_collections(base_dir=data_dir) == []
    assert object_schemas.list_schemas(base_dir=data_dir, roots=[])[0]["field_count"] == 2
    write_schema(data_dir, "invoices", text_for("id", "total", "paid", storage="append"))
    assert object_schemas.list_append_storage_collections(base_dir=data_dir) == ["invoices"]
    assert object_schemas.list_schemas(base_dir=data_dir, roots=[])[0]["field_count"] == 3
    write_schema(data_dir, "invoices", text_for("id", "total"))
    assert object_schemas.list_append_storage_collections(base_dir=data_dir) == []


def test_names_that_are_not_schema_names_are_still_refused(data_dir):
    settle()
    field_names(data_dir)
    for bad in ("bad!name", "", "../invoices", "a" * 65, None, 7, ["invoices"]):
        with pytest.raises(object_schemas.InvalidSchemaNameError):
            object_schemas.get_schema(bad, base_dir=data_dir, roots=[])


def test_a_random_run_of_edits_never_disagrees_with_a_fresh_parse(tmp_path):
    rng = random.Random(20261128)
    data_dir = tmp_path / "data"
    words = ["total", "tolls", "taxes", "price", "paid", "note"]
    path = write_schema(data_dir, "invoices", text_for("id"))
    for step in range(150):
        text = text_for("id", *rng.sample(words, rng.randrange(1, 4)))
        move = rng.random()
        if move < 0.45:
            path.write_text(text)
        elif move < 0.75:
            object_schemas.replace_schema("invoices", json.loads(text), base_dir=data_dir)
        elif move < 0.85:
            stamp = os.stat(path)
            path.write_text(text)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if rng.random() < 0.12:
            settle()
        base = data_dir if rng.random() < 0.5 else str(data_dir)
        assert object_schemas.get_schema("invoices", base_dir=base, roots=[]) == fresh(data_dir), f"step {step}"


def test_reading_from_several_threads_while_the_schema_is_replaced(data_dir):
    """Threaded workers share the cache: every answer must be one of the
    two schemas that were ever on disk, and the last one the current one."""
    stop = threading.Event()
    problems: list[str] = []
    possible = (["id", "total"], ["id", "total", "paid"])

    def reader() -> None:
        while not stop.is_set():
            try:
                seen = field_names(data_dir)
            except Exception as exc:  # noqa: BLE001
                problems.append(repr(exc))
                return
            if seen not in possible:
                problems.append(f"impossible schema: {seen}")
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    for round_ in range(40):
        object_schemas.replace_schema("invoices", json.loads(text_for("id", "total", "paid")), base_dir=data_dir)
        if round_ % 4 == 0:
            time.sleep(0.07)
        object_schemas.replace_schema("invoices", json.loads(text_for("id", "total")), base_dir=data_dir)
    stop.set()
    for thread in threads:
        thread.join()
    assert problems == []
    assert field_names(data_dir) == ["id", "total"]
    settle()
    assert field_names(data_dir) == ["id", "total"]
