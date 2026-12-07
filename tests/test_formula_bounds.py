"""A formula is non-authoritative: a bad value or a bad formula stores a
blank, quickly, and never fails or stalls the write (object_computed,
"Bounds"; docs/dron.md "Limits"; ledger dron-c4, dron-c5, dron-c6).

Before these bounds a text field holding `1e1000000` cost about 74 s of CPU
on the server's event loop for `x + 1`, and three host errors
(RecursionError, ValueError, decimal.InvalidOperation) escaped the
evaluator, so the record's write failed instead of storing a blank.

Times are CPU time (time.process_time), not wall clock, with a bound far
above the measured worst case (a few ms) and far below the old one.
"""

from __future__ import annotations

import decimal
import json
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import object_computed
import object_schemas
from object_computed import FormulaError, apply_formulas, compute_rollup, evaluate_formula

ROOT = Path(__file__).resolve().parent.parent
# Generous: the worst inputs below measure well under 50 ms each; the old
# evaluator took 0.5 s for 1e100000 and about 74 s for 1e1000000.
CPU_BOUND = 0.25


def _stored(formula, record):
    """What a write stores, with the CPU it took."""
    field = {"name": "out", "type": "computed", "formula": formula}
    started = time.process_time()
    value = apply_formulas([field], dict(record))["out"]
    return value, time.process_time() - started


def _schema(formula):
    return {"name": "widgets", "fields": [
        {"name": "id"}, {"name": "t", "type": "computed", "formula": formula}]}


# -- dron-c4: a field value with a huge exponent --------------------------

_HUGE_EXPONENT_PROBE = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
from object_computed import apply_formulas
out = {}
for formula in ("x + 1", "x * 2"):
    field = {"name": "out", "type": "computed", "formula": formula}
    started = time.process_time()
    value = apply_formulas([field], {"x": "1e1000000"})["out"]
    out[formula] = [value, time.process_time() - started]
print(json.dumps(out))
"""


def test_a_field_holding_1e1000000_is_text_and_costs_nothing():
    # In a child process with a hard timeout: the regression this guards is
    # a C-level int conversion that no signal interrupts (about 74 s), so an
    # in-process alarm would not fail fast.
    done = subprocess.run(
        [sys.executable, "-c", _HUGE_EXPONENT_PROBE, str(ROOT)],
        capture_output=True, text=True, timeout=20, check=True)
    out = json.loads(done.stdout)
    assert out["x + 1"][0] == "1e10000001"  # not a number, so + joins it, as with "abc"
    assert out["x * 2"][0] == ""  # and - * / are broken, a blank
    assert out["x + 1"][1] < CPU_BOUND and out["x * 2"][1] < CPU_BOUND


@pytest.mark.parametrize("text, number", [
    ("1e1000", True), ("1e1001", False), ("1e-1000", True), ("1e-1001", False),
    ("1" * 100, True), ("1" * 101, False), ("0" * 500 + "7", True),
    ("1." + "1" * 99, True), ("1." + "1" * 100, False), ("0e999999", True),
    (" " * 3000 + "1", False),
])
def test_where_a_text_stops_reading_as_a_number(text, number):
    # 100 significant digits, a size within 1e-1000 .. 1e1000, 2048 characters.
    assert (object_computed._to_number(text) is not None) is number


def test_a_rollup_skips_a_child_value_past_the_bounds():
    spec = {"collection": "c", "fk_field": "k", "op": "sum", "field": "v"}
    started = time.process_time()
    assert compute_rollup(spec, [{"v": "1e1000000"}, {"v": "2"}, {"v": "9" * 101}]) == "2"
    assert time.process_time() - started < CPU_BOUND


# -- dron-c5: host errors become a blank -----------------------------------

def test_a_4301_digit_integer_in_a_field_is_text_not_a_failed_write():
    # Was ValueError (Python's int-to-text limit) and a failed write.
    value, spent = _stored("x + 1", {"x": "1" * 4301})
    assert value == "1" * 4301 + "1"
    assert _stored("x - 1", {"x": "1" * 4301})[0] == ""
    assert spent < CPU_BOUND


def test_a_huge_python_int_in_the_record_is_a_blank_not_a_valueerror():
    # A caller handing in an int rather than text; str() of it would raise.
    assert _stored("x", {"x": 10 ** 5000})[0] == ""
    assert _stored("x + 1", {"x": 10 ** 5000})[0] == ""


def test_whole_number_mode_cannot_grow_a_big_int_without_limit():
    big = "9" * 100
    with pytest.raises(FormulaError, match="Number out of range"):
        evaluate_formula(" * ".join([big] * 9) + " * x * x", {"x": big})
    with pytest.raises(FormulaError, match="Number out of range"):
        evaluate_formula(" * ".join(["x"] * 11), {"x": big})
    # ten 100-digit factors (1000 digits) are still a number
    assert len(evaluate_formula(" * ".join(["x"] * 10), {"x": big})) == 1000
    with pytest.raises(FormulaError, match="Number out of range"):
        evaluate_formula("1" * 101 + " + 1", {})  # a literal is the author's: broken


def test_5000_nested_parentheses_are_a_blank_not_a_recursionerror():
    formula = "(" * 5000 + "1" + ")" * 5000
    with pytest.raises(FormulaError):
        evaluate_formula(formula, {})
    assert _stored(formula, {})[0] == ""


def test_a_long_run_of_unary_minus_does_not_recurse():
    assert evaluate_formula("-" * 999 + "1", {}) == "-1"
    assert evaluate_formula("-" * 998 + "x", {"x": "2"}) == "2"


def test_round_to_more_places_than_the_context_holds():
    # Was decimal.InvalidOperation: 2.5 to 30 places needs 31 digits.
    assert evaluate_formula("round(2.5, 30)", {}) == "2.5"
    assert evaluate_formula("round(2.5, 100000)", {}) == "2.5"
    assert evaluate_formula("round(1234567890123456789012345, 2)", {}) \
        == "1234567890123456789012345"
    # What round returns prints exactly as rounded, not cut to 28 digits
    # (review MED-2: the cut silently rounded a second time).
    assert evaluate_formula("round(x, 40)", {"x": "0." + "1" * 50}) == "0." + "1" * 40
    assert evaluate_formula("round(x, 45)", {"x": "1" * 30 + "." + "5" * 50}) \
        == "1" * 30 + "." + "5" * 44 + "6"
    assert evaluate_formula("round(x, 60)", {"x": "1" * 30 + "." + "5" * 50}) \
        == "1" * 30 + "." + "5" * 50
    assert evaluate_formula("-round(x, 18)", {"x": "123456789012.123456789012345678"}) \
        == "-123456789012.123456789012345678"
    # 99.99... (100 digits) to 98 places carries to 100.00..., still 100 digits
    assert evaluate_formula("round(x, 97)", {"x": "99." + "9" * 98}) == "100"


def test_a_round_result_past_the_digit_limit_is_out_of_range_not_text():
    # A decimal the evaluator makes with more digits than a read number may
    # have is a blank, never silently text.
    with pytest.raises(FormulaError, match="Number out of range"):
        object_computed._checked(decimal.Decimal("1." + "1" * 100))


@pytest.mark.parametrize("exc", [
    RecursionError, ValueError, decimal.InvalidOperation, ArithmeticError,
    OverflowError, TypeError,
])
def test_any_exception_inside_evaluation_is_a_formula_error(monkeypatch, exc):
    def boom(self, *args):
        raise exc("injected")
    monkeypatch.setattr(object_computed._Evaluator, "_arith", boom)
    with pytest.raises(FormulaError):
        evaluate_formula("1 * 2", {})
    assert _stored("1 * 2", {})[0] == ""


def test_memory_error_fails_the_write_rather_than_storing_a_blank(monkeypatch):
    # A full machine is not the formula's fault; a blank would hide it.
    def boom(self, *args):
        raise MemoryError
    monkeypatch.setattr(object_computed._Evaluator, "_arith", boom)
    with pytest.raises(MemoryError):
        evaluate_formula("1 * 2", {})
    with pytest.raises(MemoryError):
        apply_formulas([{"name": "out", "type": "computed", "formula": "1 * 2"}], {})

    def rollup_boom(rollup, children):
        raise MemoryError
    monkeypatch.setattr(object_computed, "_compute_rollup", rollup_boom)
    with pytest.raises(MemoryError):
        compute_rollup({"collection": "c", "fk_field": "k", "op": "sum", "field": "v"}, [])


@pytest.mark.parametrize("exc", [ValueError, decimal.InvalidOperation, KeyError, RecursionError])
def test_a_rollup_that_raises_stores_a_blank(monkeypatch, exc):
    def boom(rollup, children):
        raise exc("injected")
    monkeypatch.setattr(object_computed, "_compute_rollup", boom)
    spec = {"collection": "c", "fk_field": "k", "op": "sum", "field": "v"}
    assert compute_rollup(spec, [{"v": "1"}]) == ""


def test_keyboard_interrupt_is_not_swallowed(monkeypatch):
    def boom(self, *args):
        raise KeyboardInterrupt
    monkeypatch.setattr(object_computed._Evaluator, "_arith", boom)
    with pytest.raises(KeyboardInterrupt):
        evaluate_formula("1 * 2", {})


def test_the_callers_decimal_context_does_not_change_a_result():
    results = {}
    before = decimal.getcontext().copy()

    def run():
        # A context of the thread's own: on a free-threaded build a new thread
        # inherits the caller's context (sys.flags.thread_inherit_context),
        # so changing getcontext() in place here changed the main thread's.
        decimal.setcontext(decimal.Context(prec=3, traps=[decimal.Inexact]))
        results["v"] = evaluate_formula("0.1 / 3", {})
        results["r"] = compute_rollup(
            {"collection": "c", "fk_field": "k", "op": "avg", "field": "v"},
            [{"v": "1"}, {"v": "2"}, {"v": "2"}])

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert results["v"] == "0.03333333333333333333333333333"
    assert results["r"] == "1." + "6" * 58 + "7"
    assert decimal.getcontext().prec == before.prec
    assert decimal.getcontext().traps[decimal.Inexact] == before.traps[decimal.Inexact]


def test_a_text_join_has_a_ceiling():
    formula = " + ".join(["x"] * 200)
    value, spent = _stored(formula, {"x": "a" * 50_000})
    assert value == ""
    assert spent < CPU_BOUND
    with pytest.raises(FormulaError, match="Text result longer than 100000 characters"):
        evaluate_formula(formula, {"x": "a" * 50_000})
    # up to the ceiling a join is as before
    assert evaluate_formula(formula, {"x": "a" * 400}) == "a" * 80_000


# -- length and depth caps: at evaluation and at save ----------------------

OVER_LONG = "1 + " * 250 + "1"          # 1001 characters
OVER_DEEP = "(" * 51 + "1" + ")" * 51    # 103 characters, 51 deep
AT_THE_CAPS = ["1 + " * 249 + "1111", "(" * 50 + "1" + ")" * 50,
               "round(" * 25 + "1" + ")" * 25 + " + " + "(" * 50 + "2" + ")" * 50]


def test_the_caps_are_where_they_say():
    assert len(OVER_LONG) == object_computed.MAX_FORMULA_LENGTH + 1
    assert len(AT_THE_CAPS[0]) == object_computed.MAX_FORMULA_LENGTH


@pytest.mark.parametrize("formula", AT_THE_CAPS)
def test_a_formula_at_the_caps_runs(formula):
    assert evaluate_formula(formula, {}) != ""
    object_schemas.normalize_declaration("widgets", _schema(formula))


@pytest.mark.parametrize("formula, message", [
    (OVER_LONG, "Formula is 1001 characters long; the most is 1000"),
    (OVER_DEEP, "Formula nests parentheses more than 50 deep"),
    ("round(" * 51 + "1" + ")" * 51, "Formula nests parentheses more than 50 deep"),
])
def test_a_formula_over_a_cap_is_a_blank_at_evaluation(formula, message):
    with pytest.raises(FormulaError) as raised:
        evaluate_formula(formula, {})
    assert str(raised.value) == message
    assert _stored(formula, {})[0] == ""


@pytest.mark.parametrize("formula, message", [
    (OVER_LONG, "Formula is 1001 characters long; the most is 1000"),
    (OVER_DEEP, "Formula nests parentheses more than 50 deep"),
])
def test_a_formula_over_a_cap_is_refused_at_save(formula, message):
    # The schema API and replace_schema (normalize_schema) ...
    with pytest.raises(ValueError) as raised:
        object_schemas.normalize_schema("widgets", _schema(formula))
    assert str(raised.value) == f"widgets: field 't': formula refused: {message}"
    # ... and a package's declaration.
    with pytest.raises(ValueError, match=message):
        object_schemas.normalize_declaration("widgets", _schema(formula))


def test_a_stored_schema_over_a_cap_still_reads(tmp_path):
    # The caps refuse a save; they must never stop a box reading its own file.
    root = tmp_path / object_schemas.SCHEMAS_DIR
    root.mkdir(parents=True)
    (root / "widgets.json").write_text(json.dumps(_schema(OVER_DEEP)))
    schema = object_schemas.get_schema("widgets", base_dir=tmp_path)
    assert any(f.get("formula") == OVER_DEEP for f in schema["fields"])


def test_parentheses_in_a_string_do_not_count_toward_depth():
    formula = '"' + "(" * 200 + '" + 1'
    object_computed.check_formula_limits(formula)
    assert evaluate_formula(formula, {}) == "(" * 200 + "1"


def test_every_shipped_formula_passes_the_package_check():
    seen = 0
    for path in sorted((ROOT / "packages").glob("*/schemas/*.json")):
        for field in json.loads(path.read_text(encoding="utf-8")).get("fields", []):
            if isinstance(field, dict) and isinstance(field.get("formula"), str):
                object_computed.check_formula(field["formula"])
                seen += 1
    assert seen >= 4


# -- a property test on random huge or odd numbers -------------------------

def _odd_number(rng: random.Random) -> str:
    digits = "".join(rng.choice("0123456789") for _ in range(rng.choice([1, 50, 100, 101, 400, 4301])))
    exponent = rng.choice([0, 1, 999, 1000, 1001, 10 ** 6, 10 ** 18, -1000, -1001, -(10 ** 6)])
    return rng.choice([
        digits,
        f"{digits}e{exponent}",
        f"{rng.choice('+-')}{digits[:1]}.{digits}E{exponent}",
        f"0.{digits}",
        f" {digits[:20]}_{digits[:20]} ",
        rng.choice(["NaN", "-Infinity", "sNaN", "1e", "--1", "0x10", "1,5", "²", "1.2.3"]),
        "9" * rng.choice([1, 2047, 2048, 2049, 100_000]),
        f"1e{'9' * rng.choice([5, 20, 400])}",
    ])


FORMULAS = ["x + 1", "x - y", "x * y", "x / y", "y / x", "round(x)", "round(x, y)",
            "floor(x)", "-x", "x * x * x * x", "x + y + 1", "round(x / y, 2)", "x + \"a\""]


def test_random_huge_or_odd_numbers_are_a_value_or_a_blank_quickly():
    rng = random.Random(20261206)
    worst = 0.0
    for _ in range(1500):
        record = {"x": _odd_number(rng), "y": _odd_number(rng)}
        formula = rng.choice(FORMULAS)
        value, spent = _stored(formula, record)
        assert isinstance(value, str)
        worst = max(worst, spent)
        assert spent < CPU_BOUND, (formula, {k: v[:60] for k, v in record.items()})
        # a value that is a number reads back as one, or is a join
        for row in ({"x": record["x"]}, {"x": record["x"], "y": "1"}):
            spec = {"collection": "c", "fk_field": "k", "op": rng.choice(["sum", "min", "max", "avg"]),
                    "field": "x"}
            assert isinstance(compute_rollup(spec, [row, {"x": record["y"]}]), str)
