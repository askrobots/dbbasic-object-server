"""latest_record_change must return exactly what
list_record_changes(record_id=..., limit=1) returns -- it exists only to skip
parsing the whole (uncapped) change log on every write -- and the
_coerce_value shortcut must not change what any state value parses to."""
import json

import pytest

import object_record_changes
import object_records
import object_state


def _write_log(tmp_path, lines):
    path = object_record_changes.record_changes_file("tasks", base_dir=tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _entry(change_id, record_id, pad=""):
    return json.dumps({"change_id": change_id, "record_id": record_id, "action": "update", "pad": pad})


def _expected(tmp_path, record_id):
    found = object_record_changes.list_record_changes(
        "tasks", record_id=record_id, limit=1, base_dir=tmp_path
    )["changes"]
    return found[0] if found else None


def test_returns_the_newest_entry_for_the_record(tmp_path):
    _write_log(tmp_path, [_entry("c1", "t1"), _entry("c2", "t2"), _entry("c3", "t1"), _entry("c4", "t2")])
    got = object_record_changes.latest_record_change("tasks", "t1", base_dir=tmp_path)
    assert got["change_id"] == "c3"
    assert got == _expected(tmp_path, "t1")


def test_missing_log_and_missing_record_give_none(tmp_path):
    assert object_record_changes.latest_record_change("tasks", "t1", base_dir=tmp_path) is None
    _write_log(tmp_path, [_entry("c1", "t2")])
    assert object_record_changes.latest_record_change("tasks", "t1", base_dir=tmp_path) is None


def test_an_old_record_is_found_by_widening_past_the_first_window(tmp_path):
    # 500 later lines from other records: the target is far outside the first 64.
    _write_log(tmp_path, [_entry("first", "old")] + [_entry(f"c{i}", "busy") for i in range(500)])
    got = object_record_changes.latest_record_change("tasks", "old", base_dir=tmp_path)
    assert got["change_id"] == "first"
    assert got == _expected(tmp_path, "old")


def test_an_old_record_is_found_in_a_log_larger_than_the_tail_block(tmp_path):
    pad = "x" * 70_000
    lines = [_entry("first", "old")] + [_entry(f"c{i}", "busy", pad) for i in range(6)]
    _write_log(tmp_path, lines)
    assert object_record_changes.record_changes_file("tasks", base_dir=tmp_path).stat().st_size > object_record_changes._TAIL_BLOCK
    got = object_record_changes.latest_record_change("tasks", "old", base_dir=tmp_path)
    assert got["change_id"] == "first"
    assert got == _expected(tmp_path, "old")
    assert object_record_changes.latest_record_change("tasks", "busy", base_dir=tmp_path)["change_id"] == "c5"


def test_junk_lines_are_skipped_like_the_full_read_skips_them(tmp_path):
    _write_log(tmp_path, [_entry("c1", "t1"), "{not json", "", "[1, 2]", "42", '{"record_id": "t1"', _entry("c2", "t1")])
    assert object_record_changes.latest_record_change("tasks", "t1", base_dir=tmp_path)["change_id"] == "c2"
    _write_log(tmp_path, [_entry("c1", "t1"), "{not json", "[1, 2]"])
    assert object_record_changes.latest_record_change("tasks", "t1", base_dir=tmp_path)["change_id"] == "c1"


def test_invalid_record_id_raises_like_list_record_changes(tmp_path):
    with pytest.raises(object_records.InvalidRecordIdError):
        object_record_changes.latest_record_change("tasks", "bad id/..", base_dir=tmp_path)


@pytest.mark.parametrize(
    "value, expected",
    [("12", 12), ("-3", -3), ("1.5", 1.5), ("1e3", 1000.0), (" 7 ", 7), ("1_0", 10),
     ("hello", "hello"), ("", ""), ("nan-ish", "nan-ish"),
     ('{"a": 1}', '{"a": 1}'), ('["x"]', '["x"]'), ('"1"', '"1"'), ("{", "{")],
)
def test_coerce_value_unchanged_by_the_json_shortcut(value, expected):
    assert object_state._coerce_value(value) == expected
    assert type(object_state._coerce_value(value)) is type(expected)
