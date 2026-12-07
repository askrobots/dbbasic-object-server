"""The formula grammar in docs/dron.md ("Formula grammar") is a contract a
second engine must match. This test reads its conformance tables out of that
file and runs every row through the real evaluator, so the document and the
engine cannot disagree. It also pins the "Known quirks" the document lists.

Table row: ``| `formula` | `row as JSON` | `result as JSON string` or `ERROR` | note |``.
A row whose first cell is not in backticks is a heading and is skipped. For an
ERROR row the note holds the reference engine's message in backticks, which
this test checks too.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import object_computed
import object_schemas

DOC = Path(__file__).resolve().parent.parent / "docs" / "dron.md"
ROW = re.compile(r"^\| `(?P<a>.*?)` \| `(?P<b>.*)` \| `(?P<c>.*?)` \| (?P<d>.*) \|$")


def _block(name: str) -> list[re.Match]:
    text = DOC.read_text(encoding="utf-8")
    start = text.index(f"<!-- {name}:start -->")
    end = text.index(f"<!-- {name}:end -->")
    rows = []
    for line in text[start:end].splitlines():
        match = ROW.match(line)
        if match and match["a"] not in ("formula", "rollup"):
            rows.append(match)
    return rows


FORMULA_ROWS = _block("formula-conformance")
ROLLUP_ROWS = _block("rollup-conformance")


def test_the_tables_were_found():
    # A parser that silently finds nothing would pass everything.
    assert len(FORMULA_ROWS) >= 60
    assert len(ROLLUP_ROWS) >= 8


@pytest.mark.parametrize("match", FORMULA_ROWS, ids=lambda m: f"{m['a']} | {m['b']}")
def test_formula_row(match):
    formula, row, expected = match["a"], json.loads(match["b"]), match["c"]
    field = {"name": "out", "type": "computed", "formula": formula}
    stored = object_computed.apply_formulas([field], dict(row))["out"]
    if expected == "ERROR":
        assert stored == ""
        with pytest.raises(object_computed.FormulaError) as raised:
            object_computed.evaluate_formula(formula, dict(row))
        message = re.search(r"`(.*)`", match["d"])
        assert message and str(raised.value) == message[1]
    else:
        assert stored == json.loads(expected)
        assert object_computed.evaluate_formula(formula, dict(row)) == stored


@pytest.mark.parametrize("match", ROLLUP_ROWS, ids=lambda m: f"{m['a']} | {m['b']}")
def test_rollup_row(match):
    spec = {"collection": "x", "fk_field": "k", **json.loads(match["a"])}
    assert object_computed.compute_rollup(spec, json.loads(match["b"])) == json.loads(match["c"])


# -- Known quirks (docs/dron.md): pinned as they behave today ------------------

def test_quirk_5_whole_division_of_huge_integers_loses_digits():
    out = object_computed.evaluate_formula("1" + "2345678901" * 8 + " / 7", {})
    assert out.endswith("000000000") and len(out) == 80


def test_quirk_1_and_6_number_spelling():
    assert object_computed.evaluate_formula("1..2 + 1", {}) == "None1"
    assert object_computed.evaluate_formula("1.0 / 3", {}) == "0"
    assert object_computed.evaluate_formula("1.5 / 3", {}) == "0.5"


def test_quirk_7_formulas_run_in_declared_order_on_the_record_so_far():
    fields = [
        {"name": "p", "type": "computed", "formula": "q + 1"},
        {"name": "q", "type": "computed", "formula": "a + 1"},
        {"name": "s", "type": "computed", "formula": "s + 1"},
    ]
    out = object_computed.apply_formulas(fields, {"a": "1", "p": "", "q": "7", "s": "1"})
    assert (out["p"], out["q"], out["s"]) == ("8", "2", "2")


def test_quirk_9_a_whole_number_over_100_digits_is_text_when_read_back():
    made = object_computed.evaluate_formula("x * x", {"x": "9" * 60})
    assert len(made) == 120
    assert object_computed.evaluate_formula("y + 1", {"y": made}) == made + "1"


def test_a_blank_or_non_string_formula_leaves_the_field_alone():
    for formula in ("   ", "", 5, None, ["a"]):
        field = {"name": "w", "type": "computed", "formula": formula}
        assert object_computed.apply_formulas([field], {"w": "keep"})["w"] == "keep"


# -- What save refuses and what it lets through ------------------------------

def _schema(**field):
    return {"name": "widgets", "fields": [
        {"name": "id"}, {"name": "note", "type": "text"},
        {"name": "t", **field}]}


@pytest.mark.parametrize("formula", ["nosuchfield + 1", 5, "   "])
def test_save_accepts_a_formula_it_does_not_read(formula):
    object_schemas.normalize_declaration(
        "widgets", _schema(type="computed", formula=formula))


@pytest.mark.parametrize("formula", ["1 +", "a $ b"])
def test_a_schema_on_the_box_may_hold_a_formula_that_does_not_parse(formula):
    # Only a package is held to the grammar; a save through the schema API
    # checks the caps (tests/test_formula_bounds.py), not the syntax.
    object_schemas.normalize_schema("widgets", _schema(type="computed", formula=formula))
    with pytest.raises(ValueError, match="does not run"):
        object_schemas.normalize_declaration(
            "widgets", _schema(type="computed", formula=formula))


def test_save_refuses_a_formula_on_a_field_that_is_not_computed():
    with pytest.raises(ValueError) as raised:
        object_schemas.normalize_declaration("widgets", _schema(type="integer", formula="1"))
    assert ('formula is only evaluated on a field with "type": "computed", '
            "and this one is type 'integer'") in str(raised.value)
    with pytest.raises(ValueError) as raised:
        object_schemas.normalize_declaration("widgets", _schema(formula="1"))
    assert "type 'text' (the default)" in str(raised.value)


def test_save_refuses_a_formula_beside_a_rollup():
    rollup = {"collection": "gadgets", "fk_field": "w", "op": "sum", "field": "c"}
    with pytest.raises(ValueError) as raised:
        object_schemas.normalize_declaration(
            "widgets", _schema(type="computed", formula="1", rollup=rollup))
    assert ("has both a formula and a rollup; a computed field has one or the other "
            "(the formula's result would replace the rollup's)") in str(raised.value)
