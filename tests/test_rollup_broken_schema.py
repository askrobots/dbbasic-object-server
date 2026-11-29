"""A schema file that does not load must not turn a write that landed into a refusal.

Every create, update and delete asks which schemas roll up the collection it
wrote, and that question is asked after the row is on disk. It used to raise
the broken file's error (invalid JSON, a file named outside the schema-name
rules), so the caller was told 400 for a write that had happened: a retry
duplicated it, an action compensated for it, and the parent's rollup stayed
stale. A reported failure must mean nothing was written.

The lookup is now as best-effort as the refresh it feeds: a schema that does
not load is skipped, as the check-lock plan already skips it. Its own
declarations cannot be honoured while it does not load (writes to its own
collection are refused before anything is written, because its schema is
what they validate against). The parents that still load are refreshed, and
one a broken file declared is brought current by the next write to one of
its children once the file is fixed, or by recompute_computed_fields.
"""

import json
from pathlib import Path

import pytest

import object_records
import object_server
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request

AUTH = [("authorization", f"Token {TEST_ADMIN_TOKEN}")]


def stage(data_dir: Path) -> Path:
    schemas = data_dir / "schemas"
    schemas.mkdir(parents=True)
    rollup = {"collection": "order_lines", "fk_field": "order_id", "op": "sum", "field": "cents"}
    (schemas / "orders.json").write_text(json.dumps({"name": "orders", "fields": [
        {"name": "id"}, {"name": "lines_total", "type": "computed", "rollup": rollup}]}))
    (schemas / "order_lines.json").write_text(json.dumps({"name": "order_lines", "fields": [
        {"name": "id"}, {"name": "order_id"}, {"name": "cents", "type": "integer"}]}))
    object_records.create_collection_record("orders", {"id": "o1"}, base_dir=data_dir)
    return schemas


def total(data_dir: Path, order_id: str = "o1") -> str:
    return object_records.get_collection_record("orders", order_id, base_dir=data_dir)["lines_total"]


def line_ids(data_dir: Path) -> list[str]:
    return [row["id"] for row in object_records.read_collection_records("order_lines", base_dir=data_dir)]


BROKEN = {
    "invalid JSON": ("scratch_things.json", "{ this is not json"),
    "a name outside the schema-name rules": ("bad-name.json", json.dumps({"fields": [{"name": "id"}]})),
}


@pytest.mark.parametrize("broken", sorted(BROKEN))
def test_create_update_and_delete_succeed_and_refresh_the_parents_that_load(tmp_path, broken):
    data_dir = tmp_path / "data"
    schemas = stage(data_dir)
    name, text = BROKEN[broken]
    (schemas / name).write_text(text)

    created = object_records.create_collection_record(
        "order_lines", {"id": "l1", "order_id": "o1", "cents": "500"}, base_dir=data_dir, actor="t")
    assert created["id"] == "l1"
    assert line_ids(data_dir) == ["l1"]
    assert total(data_dir) == "500"

    object_records.update_collection_record("order_lines", "l1", {"cents": "700"},
                                            base_dir=data_dir, actor="t")
    assert total(data_dir) == "700"

    object_records.delete_collection_record("order_lines", "l1", base_dir=data_dir, actor="t")
    assert line_ids(data_dir) == []
    assert total(data_dir) == "0"


def test_a_write_to_the_broken_schemas_own_collection_is_still_refused_with_nothing_written(tmp_path):
    data_dir = tmp_path / "data"
    schemas = stage(data_dir)
    (schemas / "order_lines.json").write_text("{ this is not json")
    with pytest.raises(ValueError, match="invalid JSON"):
        object_records.create_collection_record(
            "order_lines", {"id": "l1", "order_id": "o1", "cents": "500"}, base_dir=data_dir)
    records = data_dir / "collections" / "order_lines" / "records.tsv"
    assert not records.exists() or "l1" not in records.read_text()


def test_a_parent_the_broken_file_declares_heals_once_the_file_is_fixed(tmp_path):
    """While orders.json does not load nobody can know it rolls up
    order_lines; the write lands and orders is left as it was. Fixing the
    file and writing one more child brings the parent current from every
    child, and recompute_computed_fields does the same without a write."""
    data_dir = tmp_path / "data"
    schemas = stage(data_dir)
    good = (schemas / "orders.json").read_text()
    (schemas / "orders.json").write_text("{ this is not json")

    object_records.create_collection_record(
        "order_lines", {"id": "l1", "order_id": "o1", "cents": "500"}, base_dir=data_dir)
    object_records.create_collection_record(
        "order_lines", {"id": "l2", "order_id": "o1", "cents": "200"}, base_dir=data_dir)
    assert line_ids(data_dir) == ["l1", "l2"]

    (schemas / "orders.json").write_text(good)
    assert total(data_dir) == "0", "stale: written while its declaration could not be read"
    assert object_records.recompute_computed_fields("orders", base_dir=data_dir) == 1
    assert total(data_dir) == "700"

    (schemas / "orders.json").write_text("{ this is not json")
    object_records.create_collection_record(
        "order_lines", {"id": "l3", "order_id": "o1", "cents": "50"}, base_dir=data_dir)
    (schemas / "orders.json").write_text(good)
    assert total(data_dir) == "700"
    object_records.update_collection_record("order_lines", "l3", {"cents": "60"}, base_dir=data_dir)
    assert total(data_dir) == "760", "the next write to a child recomputes from every child"


def test_over_http_the_write_is_answered_as_written_once(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    schemas = stage(data_dir)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    enable_admin_token(monkeypatch)
    (schemas / "scratch_things.json").write_text("{ this is not json")

    status, _, payload = request("/collections/order_lines/records", method="POST", headers=AUTH,
                                 body=json.dumps({"id": "l1", "order_id": "o1", "cents": 500}).encode())
    assert status == 201, payload
    assert payload["record"]["id"] == "l1"
    assert line_ids(data_dir) == ["l1"]
    assert total(data_dir) == "500"

    status, _, payload = request("/collections/order_lines/records/l1", method="PUT", headers=AUTH,
                                 body=json.dumps({"cents": 900}).encode())
    assert status == 200, payload
    assert total(data_dir) == "900"

    status, _, payload = request("/collections/order_lines/records/l1", method="DELETE", headers=AUTH)
    assert status == 200, payload
    assert line_ids(data_dir) == []
    assert total(data_dir) == "0"
