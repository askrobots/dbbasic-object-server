"""scripts/junit_annotations.py: CI names its failing tests where anyone can read them."""
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "junit_annotations", Path(__file__).resolve().parent.parent / "scripts" / "junit_annotations.py")
junit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(junit)

XML = """<?xml version="1.0"?><testsuites><testsuite>
<testcase classname="tests.test_a" name="test_ok"/>
<testcase classname="tests.test_a" name="test_bad[x,y]"><failure message="assert 1 == 2&#10;more">trace</failure></testcase>
<testcase classname="tests.test_b" name="test_err"><error message="boom: 50%">trace</error></testcase>
<testcase classname="tests.test_c" name="test_skip"><skipped message="no"/></testcase>
</testsuite></testsuites>"""


def test_lists_every_failure_then_one_annotation_each(tmp_path, capsys):
    path = tmp_path / "junit.xml"
    path.write_text(XML)
    assert junit.main(["x", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::error title=2 failing tests::")
    assert "tests/test_a.py::test_bad[x,y]: assert 1 == 2%0Atests/test_b.py::test_err: boom: 50%25" in lines[0]
    assert lines[1] == "::error file=tests/test_a.py,title=tests/test_a.py%3A%3Atest_bad[x%2Cy]::assert 1 == 2"
    assert lines[2] == "::error file=tests/test_b.py,title=tests/test_b.py%3A%3Atest_err::boom: 50%25"
    assert len(lines) == 3


def test_no_failures_prints_nothing_and_a_missing_file_only_warns(tmp_path, capsys):
    path = tmp_path / "junit.xml"
    path.write_text('<testsuites><testsuite><testcase classname="t" name="ok"/></testsuite></testsuites>')
    assert junit.main(["x", str(path)]) == 0
    assert capsys.readouterr().out == ""
    assert junit.main(["x", str(tmp_path / "missing.xml")]) == 0
    assert capsys.readouterr().out.startswith("::warning::no readable JUnit file")
