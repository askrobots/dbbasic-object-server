"""docs/ and the README never point at code by line number.

`object_records.py:5411` is wrong after the next commit to that file, and
nothing notices: name the function (`object_records._is_empty`) instead."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LINE_REFERENCE = re.compile(r"[A-Za-z0-9_./-]+\.py:\d+(?:-\d+)?")


def line_references(text):
    return LINE_REFERENCE.findall(text)


def test_the_pattern_finds_line_references_and_spares_names():
    assert line_references("see `object_records.py:5411`, `5546`") == ["object_records.py:5411"]
    assert line_references("delete (object_records.py:1384-1487)") == ["object_records.py:1384-1487"]
    assert line_references("tests/test_x.py:12: AssertionError") == ["tests/test_x.py:12"]
    assert line_references("`object_records._is_empty`, `tests/test_x.py::test_y`, port 8001") == []


def test_no_doc_points_at_code_by_line_number():
    files = sorted((REPO / "docs").glob("*.md")) + [REPO / "README.md"]
    assert len(files) > 30
    found = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
            found += [f"{path.relative_to(REPO)} line {number}: {ref}" for ref in line_references(line)]
    assert not found, (
        "Line numbers go stale with the next commit; name the function instead "
        "(`module.function`):\n" + "\n".join(found)
    )
