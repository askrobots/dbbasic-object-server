"""The rollup-parents index is kept only while the schema files prove it current.

Every write asks "which schemas roll up this collection", and answering
meant loading every schema (about 8 ms with 102 of them). The answer is now
built once per state of the schemas directory. A stale answer here is silent
and wrong in the worst way: a parent's total stops moving, or keeps being
recomputed from a rollup that was removed. So every test changes the disk the
way some other writer would (the API, the installer, an editor) and checks
the very next call, against the uncached scan and against real writes.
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
    """Wait until an index built now may be kept (_ROLLUP_PARENTS_RACY_NS)."""
    time.sleep(object_records._ROLLUP_PARENTS_RACY_NS / 1e9 + 0.03)


def rollup(name: str, source: str, fk: str = "parent_id") -> dict:
    return {"name": name, "type": "computed", "rollup": {"collection": source, "fk_field": fk, "op": "count"}}


def schema_text(*extra_fields: dict) -> str:
    return json.dumps({"fields": [{"name": "id"}, {"name": "title"}, {"name": "parent_id"}, *extra_fields]})


def write_schema(data_dir: Path, name: str, *extra_fields: dict) -> Path:
    path = data_dir / "schemas" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(schema_text(*extra_fields))
    return path


def parents(data_dir: Path, source: str):
    return object_records._rollup_parents_for_source(source, base_dir=data_dir, roots=[])


def scanned(data_dir: Path, source: str):
    return object_records._scan_rollup_parents_for_source(source, base_dir=data_dir, roots=[])


def parent_names(data_dir: Path, source: str) -> list[str]:
    return [name for name, _specs in parents(data_dir, source)]


@pytest.fixture
def builds(monkeypatch):
    """Counts index builds, to tell a kept index from a rebuilt one."""
    calls = []
    real = object_records._build_rollup_parent_index

    def counting(base_dir, roots):
        calls.append(1)
        return real(base_dir, roots)

    monkeypatch.setattr(object_records, "_build_rollup_parent_index", counting)
    return calls


@pytest.fixture
def data_dir(tmp_path):
    data_dir = tmp_path / "data"
    write_schema(data_dir, "lines")
    write_schema(data_dir, "orders", rollup("line_count", "lines"), rollup("note_count", "notes"))
    write_schema(data_dir, "batches", rollup("line_count", "lines"))
    write_schema(data_dir, "notes", rollup("reply_count", "notes"))  # rolls up itself: never a parent of itself
    write_schema(data_dir, "plain")
    return data_dir


def test_the_index_answers_what_the_scan_answers_for_every_collection(data_dir):
    settle()
    for source in ("lines", "notes", "orders", "batches", "plain", "no_such_collection"):
        assert parents(data_dir, source) == scanned(data_dir, source), source
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    assert parent_names(data_dir, "notes") == ["orders"], "a collection is never its own rollup parent"
    assert parent_names(data_dir, "plain") == []


def test_a_settled_schemas_directory_is_indexed_once(data_dir, builds):
    settle()
    first = parents(data_dir, "lines")
    assert len(builds) == 1
    for source in ("lines", "notes", "orders", "plain"):
        parents(data_dir, source)
    assert len(builds) == 1, "unchanged schema files must not be loaded again"
    # Callers own what they get: emptying it must not empty the next answer.
    first[0][1].clear()
    first.clear()
    assert parents(data_dir, "lines") == scanned(data_dir, "lines")
    assert len(builds) == 1


def test_a_rollup_added_through_the_schema_api_is_seen_by_the_next_call(data_dir):
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    object_schemas.replace_schema(
        "plain", json.loads(schema_text(rollup("line_count", "lines"))), base_dir=data_dir
    )
    assert parent_names(data_dir, "lines") == ["batches", "orders", "plain"]
    object_schemas.replace_schema("plain", json.loads(schema_text()), base_dir=data_dir)
    assert parent_names(data_dir, "lines") == ["batches", "orders"]


def test_a_schema_edited_by_hand_in_place_is_seen_by_the_next_call(data_dir):
    """An editor that writes in place does not touch the directory, and
    this edit keeps the file the same size: only the file's own times can
    give it away."""
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    path = data_dir / "schemas" / "batches.json"
    text = path.read_text()
    edited = text.replace('"collection": "lines"', '"collection": "notes"')
    assert len(edited) == len(text)
    path.write_text(edited)
    assert parent_names(data_dir, "lines") == ["orders"]
    assert parent_names(data_dir, "notes") == ["batches", "orders"]
    settle()
    assert parent_names(data_dir, "notes") == ["batches", "orders"]
    path.write_text(text)
    assert parent_names(data_dir, "lines") == ["batches", "orders"]


def test_a_schema_file_created_or_deleted_is_seen_by_the_next_call(data_dir):
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    path = write_schema(data_dir, "shipments", rollup("line_count", "lines"))
    assert parent_names(data_dir, "lines") == ["batches", "orders", "shipments"]
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders", "shipments"]
    path.unlink()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    (data_dir / "schemas" / "batches.json").unlink()
    assert parent_names(data_dir, "lines") == ["orders"]


def test_installing_a_package_that_declares_a_rollup_is_seen_by_the_next_call(data_dir, tmp_path):
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    package_dir = tmp_path / "packages" / "app-pallets"
    (package_dir / "schemas").mkdir(parents=True)
    (package_dir / object_packages.MANIFEST_FILE).write_text(json.dumps({
        "id": "app-pallets", "name": "Pallets", "version": "0.1.0",
        "schemas": [{"collection": "pallets", "path": "schemas/pallets.json"}],
    }))
    (package_dir / "schemas" / "pallets.json").write_text(schema_text(rollup("line_count", "lines")))
    object_packages.install_package(
        "app-pallets", root=tmp_path / "packages", base_dir=data_dir, object_roots=[tmp_path / "objects"]
    )
    assert parent_names(data_dir, "lines") == ["batches", "orders", "pallets"]
    # Taking the package's schema out again, as an operator removing it would.
    (data_dir / "schemas" / "pallets.json").unlink()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]


def test_a_write_updates_a_parent_whose_rollup_was_declared_a_moment_ago(data_dir):
    """End to end, through the write path: the first child write after the
    schema changes must move the new parent's count, and the first one after
    the rollup is removed must not."""
    create = object_records.create_collection_record
    get = object_records.get_collection_record
    create("plain", {"id": "p1", "title": "parent"}, base_dir=data_dir, roots=[])
    settle()
    create("lines", {"id": "l1", "title": "one", "parent_id": "p1"}, base_dir=data_dir, roots=[])
    assert "line_count" not in get("plain", "p1", base_dir=data_dir, roots=[])

    object_schemas.replace_schema(
        "plain", json.loads(schema_text(rollup("line_count", "lines"))), base_dir=data_dir
    )
    create("lines", {"id": "l2", "title": "two", "parent_id": "p1"}, base_dir=data_dir, roots=[])
    assert get("plain", "p1", base_dir=data_dir, roots=[])["line_count"] == "2"

    (data_dir / "schemas" / "plain.json").write_text(schema_text({"name": "line_count"}))
    create("lines", {"id": "l3", "title": "three", "parent_id": "p1"}, base_dir=data_dir, roots=[])
    assert get("plain", "p1", base_dir=data_dir, roots=[])["line_count"] == "2", (
        "the rollup was removed from the schema: the stored number must stop moving"
    )


def test_two_schema_changes_in_the_same_instant_are_both_seen(data_dir, builds):
    settle()
    parents(data_dir, "lines")
    write_schema(data_dir, "plain", rollup("line_count", "lines"))
    before = len(builds)
    assert parent_names(data_dir, "lines") == ["batches", "orders", "plain"]
    assert parent_names(data_dir, "lines") == ["batches", "orders", "plain"]
    assert len(builds) == before, "nothing may be indexed while a schema file is this fresh"
    write_schema(data_dir, "plain")
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    settle()
    parents(data_dir, "lines")
    parents(data_dir, "lines")
    assert len(builds) == before + 1, "once the files have settled the index is kept again"


def test_a_schema_that_does_not_load_is_skipped_and_never_cached(data_dir, builds):
    """The lookup runs after the write has landed, so a schema file that
    does not load is skipped rather than raised (it used to fail every write
    to any other collection after the row was written; see
    test_rollup_broken_schema.py). Its own rollups are unknowable while it is
    broken. Nothing about the broken state may be remembered past the file
    being fixed."""
    settle()
    path = data_dir / "schemas" / "batches.json"
    good = path.read_text()
    path.write_text("{ not json")
    settle()
    before = len(builds)
    for _ in range(2):
        assert parent_names(data_dir, "lines") == ["orders"]
        assert [name for name, _ in scanned(data_dir, "lines")] == ["orders"]
    assert len(builds) == before + 2, "an index with a schema that does not load is never kept"
    assert parents(data_dir, "batches") == scanned(data_dir, "batches") == []
    path.write_text(good)
    assert parent_names(data_dir, "lines") == ["batches", "orders"]

    (data_dir / "schemas" / "bad-name.json").write_text(schema_text(rollup("line_count", "lines")))
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    assert [name for name, _ in scanned(data_dir, "lines")] == ["batches", "orders"]
    (data_dir / "schemas" / "bad-name.json").unlink()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]


def test_a_symlinked_schema_file_is_never_indexed(data_dir, builds, tmp_path):
    """A link's target can be rewritten without the link, or the schemas
    directory, changing at all."""
    target = data_dir / "schemas" / "shared-definition.data"
    target.write_text(schema_text(rollup("line_count", "lines")))
    os.symlink(target, data_dir / "schemas" / "linked.json")
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "linked", "orders"]
    target.write_text(schema_text())
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    assert builds == [], "an index over a symlink must never be built, let alone kept"


def test_no_schemas_directory_then_one_appearing(tmp_path):
    data_dir = tmp_path / "data"
    assert parents(data_dir, "lines") == []
    settle()
    assert parents(data_dir, "lines") == []
    write_schema(data_dir, "orders", rollup("line_count", "lines"))
    assert parent_names(data_dir, "lines") == ["orders"]


def test_the_schemas_directory_removed_leaves_no_parents(data_dir):
    import shutil

    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    shutil.rmtree(data_dir / "schemas")
    assert parents(data_dir, "lines") == scanned(data_dir, "lines") == []
    settle()
    assert parents(data_dir, "lines") == []


def test_a_random_run_of_schema_changes_never_disagrees_with_the_scan(tmp_path):
    rng = random.Random(20261128)
    data_dir = tmp_path / "data"
    names = ["alpha", "beta", "gamma", "delta", "epsilon"]
    sources = ["lines", "notes", "alpha", "beta"]
    write_schema(data_dir, "alpha")
    for step in range(100):
        name = rng.choice(names)
        path = data_dir / "schemas" / f"{name}.json"
        move = rng.random()
        if move < 0.55:
            fields = [rollup(f"c{i}", rng.choice(sources)) for i in range(rng.randrange(3))]
            if rng.random() < 0.5:
                write_schema(data_dir, name, *fields)
            else:
                object_schemas.replace_schema(name, json.loads(schema_text(*fields)), base_dir=data_dir)
        elif move < 0.75:
            path.unlink(missing_ok=True)
        if rng.random() < 0.15:
            settle()
        for source in sources:
            assert parents(data_dir, source) == scanned(data_dir, source), f"step {step}, {source}"


def test_asking_from_several_threads_while_schemas_change(data_dir):
    """Threaded workers share the index. Every answer must be one the
    schema files could have given at some moment, and the last one right."""
    stop = threading.Event()
    problems: list[str] = []
    possible = {("batches", "orders"), ("batches", "orders", "plain")}

    def reader() -> None:
        while not stop.is_set():
            try:
                seen = tuple(parent_names(data_dir, "lines"))
            except Exception as exc:  # noqa: BLE001
                problems.append(repr(exc))
                return
            if seen not in possible:
                problems.append(f"impossible answer: {seen}")
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    for round_ in range(30):
        object_schemas.replace_schema(
            "plain", json.loads(schema_text(rollup("line_count", "lines"))), base_dir=data_dir
        )
        if round_ % 4 == 0:
            time.sleep(0.07)
        object_schemas.replace_schema("plain", json.loads(schema_text()), base_dir=data_dir)
    stop.set()
    for thread in threads:
        thread.join()
    assert problems == []
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
    settle()
    assert parent_names(data_dir, "lines") == ["batches", "orders"]
