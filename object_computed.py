"""Formula and rollup fields: derived values, materialized on write.

The spreadsheet feature (plan/formula-rollup-spec.md): a `type: computed`
field may declare either

    {"name": "full_name", "type": "computed",
     "formula": "first_name + \" \" + last_name"}

    {"name": "debit_total_cents", "type": "computed",
     "rollup": {"collection": "fin_journal_lines", "fk_field": "journal_id",
                "op": "sum", "field": "debit_cents"}}

and object_records keeps the stored value current: formulas recompute on
every write of the record itself; rollups recompute on writes/deletes in the
source collection (see object_records._recompute_rollups_for_source). Values
are STORED in the TSV — so lists, tables, detail, search, 58 filters, sort,
realtime, and backups all see them with zero UI changes.

The formula language is deliberately tiny and is evaluated by a
recursive-descent interpreter in this module — never Python eval. Grammar:

    expr   := term (("+" | "-") term)*
    term   := factor (("*" | "/") factor)*
    factor := NUMBER | STRING | IDENT | "(" expr ")" | "-" factor

    call   := IDENT "(" expr ("," expr)* ")"      -- round(x[, places]), floor(x)

`+` is numeric addition when both operands parse as numbers, else string
concatenation.

## Numbers are exact (decision 3, 2026-11-30)

Operands used to be parsed through float, so `total_cents -
amount_paid_cents` restated a total of 2**53 + 1 as 2**53 and `amount_cents
* rate_bps / 10000` stored "101.805" in a cents field. Both are money
errors (doctrine #10: no float touches money). Now:

- An operand that is a whole number is a Python int, and +, -, * on ints
  stay ints: exact up to 1001 digits (an ETH balance in wei is 10**18 and
  up; "Bounds" below).
- A fractional operand ("1.5") is a Decimal, never a float.
- `/` divides in Decimal (the only place a fraction can appear from
  integers). A formula whose operands are ALL whole numbers is an integer
  formula -- it fills an integer field such as a *_cents one -- so its
  result is rounded half-up to a whole number once, at the end, not at
  each division. 1234 * 825 / 10000 = 101.805 is stored as 102.
- A formula with any fractional operand keeps its fraction (a measure, a
  rate), printed without float noise.
- round(x) rounds half-up to a whole number, round(x, n) to n places, and
  floor(x) rounds down, for a formula that wants its rounding said out
  loud (a floor where the shop wants to give the customer the half cent).

Failure posture: a broken formula (unknown token, division by
zero, non-numeric arithmetic) yields an EMPTY value and never fails the
caller's write — derived values are non-authoritative, the opposite of
pre-write hooks (a broken gate must fail closed; a broken caption must not
block a save).

## Bounds (2026-12-06, ledger dron-c4, dron-c5, dron-c6)

Writing the grammar down (docs/dron.md, "Formula grammar") found that the
failure posture above did not hold, and that one field value could stall a
write for a minute:

- Text such as `1e1000000` is a number to Decimal, and turning it into a
  whole number built a million-digit int: about 74 s of CPU for `x + 1`,
  on the event loop (object_server._storage_write calls the record write
  in the async handler, not in a thread). Anyone who could fill a text
  field a formula reads could do that on every write.
- The host's own errors escaped as something other than FormulaError, so
  the write failed instead of storing a blank: RecursionError (5000 nested
  parentheses or unary minuses), ValueError (an int over Python's 4300-digit
  int-to-text limit), decimal.InvalidOperation (round(2.5, 30) needed 31
  digits in a 28-digit context).

So, all in the evaluator and all as FormulaError (a blank), never a hang:

- Reading a text as a number (_to_number) gives up on a text longer than
  _MAX_NUMBER_TEXT characters, more than _MAX_DIGITS significant digits, or
  a size outside 1e-1000 up to (not including) 1e1001 (adjusted exponent within
  _MAX_EXPONENT). Such a text is NOT a number: it behaves exactly as `abc`
  does (`+` joins it, `- * /` are broken), the grammar's existing
  "not a number" path. A field value is data, and a formula must not break
  because a user typed a long string of digits into it; the join is what
  `+` already does with any other text. 100 digits is three times a wei
  balance (~30 digits) and far past any amount or quantity; 1e+-1000 is
  far past any physical or monetary magnitude. Both keep every int below
  Python's 4300-digit limit with room for one multiplication.
- A number literal in the formula past the same bounds is a broken formula
  (the author wrote it; a package declaring one is refused at install).
- Every number the evaluator makes is checked (_checked): a result whose
  size is 1e1001 or more, or below 1e-1000 and not zero, is a broken
  formula ("Number out of range"), so a chain of multiplications cannot
  grow a big int without limit.
- A text join longer than _MAX_JOIN characters is a broken formula: it
  would otherwise grow per `+` and could pass the TSV field limit.
- A formula longer than MAX_FORMULA_LENGTH characters, or nesting
  parentheses (groups and calls) deeper than MAX_FORMULA_DEPTH, is a broken
  formula. Unary minus no longer recurses (a run of `-` is counted), so
  parentheses are the only nesting. Saves refuse a formula over either cap
  (check_formula_limits); a package's formula must also parse
  (check_formula).
- Evaluation runs in its own decimal context (_CONTEXT: precision 28 as
  before, exponents bounded, Overflow trapped) so a caller's thread context
  cannot change a result, and any Exception raised inside it becomes a
  FormulaError, except MemoryError, which fails the write (a full machine is
  not the formula's fault and must not be hidden as a blank).
  BaseException (KeyboardInterrupt, SystemExit) passes.
- round(x, n) quantizes in a 128-digit context, and when x already has no
  more than n places it is returned as it is: round(2.5, 30) is 2.5. What
  round(x, n) returns prints exactly as rounded (_Exact), not cut to 28
  digits; arithmetic on it is ordinary 28-digit arithmetic again.

The formula is parsed into a small tree first and then evaluated, so the
caps and the syntax can be checked without evaluating (at save). The
evaluation order of leaves, and every message the conformance table pins,
is unchanged; when a formula is broken twice over (a syntax error after a
non-number) the syntax error is now the one reported.
"""

from __future__ import annotations

import functools
from decimal import (
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any, Iterable, Mapping

ROLLUP_OPS = ("sum", "count", "min", "max", "avg")


class FormulaError(ValueError):
    """Raised internally for any formula parse/eval problem."""


# ---------------------------------------------------------------------------
# Limits (see "Bounds" in the module docstring; docs/dron.md "Limits")
# ---------------------------------------------------------------------------

# The longest formula, in characters. The longest shipped one is 71.
MAX_FORMULA_LENGTH = 1000
# The deepest nesting of parentheses (a group or a call's argument list).
# A few levels is the most a readable formula uses; 50 keeps the recursive
# parser and evaluator far inside Python's recursion limit.
MAX_FORMULA_DEPTH = 50
# A text is read as a number only with at most this many significant digits
_MAX_DIGITS = 100
# ...and an adjusted exponent within +-this (zero is always a number).
_MAX_EXPONENT = 1000
# ...and only if it is at most this long, before trimming: bounds the work
# of even looking at a field value (a TSV field may be 16 MiB).
_MAX_NUMBER_TEXT = 2048
# The longest text a `+` join may build.
_MAX_JOIN = 100_000
# Every int the evaluator makes is below this in size.
_INT_LIMIT = 10 ** (_MAX_EXPONENT + 1)
# round(x, n) quantizes here: more digits than any operand can carry.
_ROUND_PRECISION = 128

# Evaluation's own decimal context. prec 28 is what Python's default context
# gave every formula until now (docs/dron.md quirk 5), and the rounding is
# the default's too; the exponent range is far wider than any value the
# checks above let through, so it is a backstop, trapped rather than turned
# into Infinity.
_CONTEXT = Context(
    prec=28,
    rounding=ROUND_HALF_EVEN,
    Emax=4 * _MAX_EXPONENT,
    Emin=-4 * _MAX_EXPONENT,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

_OPS = set("+-*/(),")


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in _OPS:
            tokens.append(("op", ch))
            i += 1
            continue
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 1
            if j >= n:
                raise FormulaError("Unterminated string literal")
            tokens.append(("str", text[i + 1 : j]))
            i = j + 1
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
            j = i
            while j < n and (text[j].isdigit() or text[j] == "."):
                j += 1
            tokens.append(("num", text[i:j]))
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            tokens.append(("ident", text[i:j]))
            i = j
            continue
        raise FormulaError(f"Unexpected character in formula: {ch!r}")
    return tokens


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------


_FUNCTIONS = ("round", "floor")
@functools.lru_cache(maxsize=256)
def _power_of_ten(exponent: int) -> int:
    return 10 ** exponent


# Wide enough to hold any coefficient _to_number accepts (_MAX_DIGITS) exactly.
_COEFFICIENT_CONTEXT = Context(prec=2 * _MAX_DIGITS)


def _whole_to_int(number: Decimal) -> int:
    """int(number) for a whole Decimal, without int()'s cost on a large
    exponent: int(Decimal('9e1000')) builds the int digit by digit (about
    24 us), coefficient * a cached power of ten is about 3 us. A rollup reads
    every child on every child write (review of fix/formula-bounds, MED-1)."""
    exponent = number.as_tuple().exponent
    if exponent <= 0:
        return int(number)
    return int(number.scaleb(-exponent, _COEFFICIENT_CONTEXT)) * _power_of_ten(exponent)


def _to_number(value: Any):
    """int for a whole number, Decimal for a fraction, None for text.

    Never float: a float operand (a caller passing one in) is read through
    its repr so 0.1 is 0.1, and a non-finite value is not a number. A value
    past the bounds (module docstring, "Bounds") is not a number either;
    nothing here does work that grows with the value's exponent."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if -_INT_LIMIT < value < _INT_LIMIT else None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, float):
        number = Decimal(repr(value))
    else:
        text = value if isinstance(value, str) else str(value)
        if len(text) > _MAX_NUMBER_TEXT:
            return None
        text = text.strip()
        if not text:
            return None
        signed = text[0] in "+-"
        body = text[1:] if signed else text
        if body.isdecimal():
            # What the regex ^[+-]?\d+$ matched (an optional sign, then decimal
            # digits), without a regex scan of up to 2048 characters, and
            # int() of the significant digits only: a long run of leading
            # zeros cost a rollup's every child read (review MED-1).
            digits = body.lstrip("0")
            if len(digits) > _MAX_DIGITS:
                return None
            number = int(digits) if digits else 0
            return -number if text[0] == "-" else number
        try:
            number = Decimal(text)
        except (InvalidOperation, ValueError):
            return None
    if not number.is_finite():
        return None
    if number.is_zero():
        return 0
    if (len(number.as_tuple().digits) > _MAX_DIGITS
            or abs(number.adjusted()) > _MAX_EXPONENT):
        return None
    if number == number.to_integral_value():
        return _whole_to_int(number)
    return number


class _Exact(Decimal):
    """A decimal round(x, n) returned: printed exactly as rounded.

    Every other decimal result prints at the context's 28 significant digits
    (docs/dron.md quirk 5). A rounded one must not: round(x, 18) on a
    30-digit coin amount printed its last digits rounded half-even a second
    time, and round(1234567890123456789012345678.99, 2) lost its cents
    (review of fix/formula-bounds, MED-2; before the bounds both were a
    blank). Arithmetic on it gives a plain Decimal again, so `round(x, 2) +
    1` is ordinary arithmetic; negation keeps it exact."""

    __slots__ = ()


# Prints an _Exact without rounding: wider than any value _to_number keeps.
_EXACT_CONTEXT = Context(prec=_ROUND_PRECISION, rounding=ROUND_HALF_UP)


def _exact(value):
    return _Exact(value) if isinstance(value, Decimal) else value


def _checked(value):
    """A number the evaluator made, held to the same size; past it the
    formula is broken (it is the formula's own arithmetic, not a value
    someone typed). A decimal with more significant digits than a read
    number may have is out of range too, never silently text."""
    if isinstance(value, int):
        if -_INT_LIMIT < value < _INT_LIMIT:
            return value
        raise FormulaError("Number out of range")
    if not value.is_finite():
        raise FormulaError("Number out of range")
    if not value.is_zero() and abs(value.adjusted()) > _MAX_EXPONENT:
        raise FormulaError("Number out of range")
    if len(value.as_tuple().digits) > _MAX_DIGITS:
        raise FormulaError("Number out of range")
    return _to_number(value)


# ---------------------------------------------------------------------------
# Parser: formula text -> tree. No evaluation, no record, no side effects.
#
#   ("num", text)              a literal (its value is read at evaluation)
#   ("str", text)              a string literal
#   ("field", name)
#   ("neg", count, node)       a run of unary minus (iterative, not nested)
#   ("call", name, [node...])
#   ("chain", first, [(op, node), ...])   + - or * / , left to right
# ---------------------------------------------------------------------------


def check_formula_limits(formula: str) -> None:
    """Refuse a formula over the length or depth cap, without tokenizing.

    For a save of a schema already on a box: the caps only, not the syntax
    (docs/dron.md "What is refused when the schema is saved"). Parentheses
    inside a string literal are not counted; an unterminated string counts
    to the end, as the tokenizer reads it."""
    if len(formula) > MAX_FORMULA_LENGTH:
        raise FormulaError(
            f"Formula is {len(formula)} characters long; the most is {MAX_FORMULA_LENGTH}")
    depth = 0
    in_string = False
    for ch in formula:
        if ch == '"':
            in_string = not in_string
        elif in_string:
            continue
        elif ch == "(":
            depth += 1
            if depth > MAX_FORMULA_DEPTH:
                raise FormulaError(
                    f"Formula nests parentheses more than {MAX_FORMULA_DEPTH} deep")
        elif ch == ")":
            depth = max(0, depth - 1)


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens = tokens
        self.pos = 0

    def _peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def _next(self):
        token = self._peek()
        self.pos += 1
        return token

    def expr(self):
        first = self.term()
        rest = []
        while self._peek() == ("op", "+") or self._peek() == ("op", "-"):
            _, op = self._next()
            rest.append((op, self.term()))
        return ("chain", first, rest) if rest else first

    def term(self):
        first = self.factor()
        rest = []
        while self._peek() == ("op", "*") or self._peek() == ("op", "/"):
            _, op = self._next()
            rest.append((op, self.factor()))
        return ("chain", first, rest) if rest else first

    def factor(self):
        minus = 0
        while self._peek() == ("op", "-"):
            self._next()
            minus += 1
        kind, text = self._next()
        if kind == "num":
            node = ("num", text)
            _check_literal(text)
        elif kind == "str":
            node = ("str", text)
        elif kind == "ident":
            if self._peek() == ("op", "(") and text in _FUNCTIONS:
                node = self._call(text)
            else:
                node = ("field", text)
        elif (kind, text) == ("op", "("):
            # No depth count here: parse_formula ran check_formula_limits
            # first, which counts every "(" not in a string, so the parser
            # never nests deeper than MAX_FORMULA_DEPTH.
            node = self.expr()
            if self._next() != ("op", ")"):
                raise FormulaError("Missing closing parenthesis")
        else:
            raise FormulaError(f"Unexpected token: {text!r}")
        return ("neg", minus, node) if minus else node

    def _call(self, name):
        self._next()  # "("
        args = [self.expr()]
        while self._peek() == ("op", ","):
            self._next()
            args.append(self.expr())
        if self._next() != ("op", ")"):
            raise FormulaError("Missing closing parenthesis")
        if name == "floor" and len(args) != 1:
            raise FormulaError("floor() takes one argument")
        if len(args) > 2:
            raise FormulaError("round() takes one or two arguments")
        return ("call", name, args)


def _check_literal(text: str) -> None:
    """A literal that reads as a decimal but past the bounds is the
    author's mistake: broken, not text. A malformed one (`1.2.3`) is left
    to evaluation, which reads it as nothing (docs/dron.md quirk 1)."""
    if len(text) > _MAX_NUMBER_TEXT:
        raise FormulaError("Number out of range")
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return
    if _to_number(number) is None and number.is_finite():
        raise FormulaError("Number out of range")


def parse_formula(formula: str):
    """The formula's tree; FormulaError for anything that cannot run."""
    check_formula_limits(formula)
    parser = _Parser(_tokenize(formula))
    tree = parser.expr()
    if parser.pos != len(parser.tokens):
        raise FormulaError("Trailing tokens in formula")
    return tree


def check_formula(formula: str) -> None:
    """Raise FormulaError unless the formula parses within the caps (for a
    package's declaration, held to the grammar at install)."""
    with localcontext(_CONTEXT):
        parse_formula(formula)


# ---------------------------------------------------------------------------
# Evaluator
# ---------------------------------------------------------------------------


class _Evaluator:
    def __init__(self, record: Mapping[str, Any]):
        self.record = record
        # Did any operand carry a fraction? Decides whether the result is
        # an integer formula (rounded half-up at the end) or a decimal one.
        self.fractional = False
        self.explicit = False

    def _operand(self, value):
        """A leaf of the expression (a literal or a field): notes whether it
        carries a fraction. Intermediate results never count, or (a / b) * c
        would turn an integer formula into a decimal one."""
        number = _to_number(value)
        if isinstance(number, Decimal):
            self.fractional = True
        return number

    def eval(self, node):
        kind = node[0]
        if kind == "num":
            return self._operand(node[1])
        if kind == "str":
            return node[1]
        if kind == "field":
            value = self.record.get(node[1], "")
            self._operand(value)
            return value
        if kind == "neg":
            value = self.eval(node[2])
            for _ in range(node[1]):
                inner = _to_number(value)
                if inner is None:
                    raise FormulaError("Cannot negate a non-number")
                value = _Exact(inner.copy_negate()) if isinstance(inner, _Exact) else -inner
            return value
        if kind == "call":
            return self._call(node[1], [self.eval(arg) for arg in node[2]])
        value = self.eval(node[1])
        for op, right_node in node[2]:
            right = self.eval(right_node)
            if op == "+":
                value = self._plus(value, right)
            else:
                value = self._arith(value, right, op)
        return value

    def _plus(self, value, right):
        left_n, right_n = _to_number(value), _to_number(right)
        if left_n is not None and right_n is not None:
            return _checked(left_n + right_n)
        left_s, right_s = str(value), str(right)
        if len(left_s) + len(right_s) > _MAX_JOIN:
            raise FormulaError(f"Text result longer than {_MAX_JOIN} characters")
        return left_s + right_s

    def _call(self, name, args):
        number = _to_number(args[0])
        if number is None:
            raise FormulaError(f"Non-numeric argument to {name}()")
        if name == "floor":
            return int(Decimal(number).to_integral_value(rounding=ROUND_FLOOR))
        places = _to_number(args[1]) if len(args) == 2 else 0
        if not isinstance(places, int) or places < 0:
            raise FormulaError("round()'s places is a whole number, 0 or more")
        if places == 0:
            return int(Decimal(number).to_integral_value(rounding=ROUND_HALF_UP))
        # An explicit number of places is a decimal result by request.
        self.explicit = True
        exact = Decimal(number)
        if -exact.as_tuple().exponent <= places:
            # Already no more places than asked for: nothing to round. (A
            # quantize to 30 places needed 31 digits, past the context's 28.)
            return _exact(number)
        with localcontext() as ctx:
            ctx.prec = _ROUND_PRECISION
            rounded = exact.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        return _exact(_checked(rounded))

    def _arith(self, left, right, op):
        left_n, right_n = _to_number(left), _to_number(right)
        if left_n is None or right_n is None:
            raise FormulaError(f"Non-numeric operand for {op!r}")
        if op == "-":
            return _checked(left_n - right_n)
        if op == "*":
            return _checked(left_n * right_n)
        if right_n == 0:
            raise FormulaError("Division by zero")
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            return _checked(Decimal(left_n) / Decimal(right_n))


# Enough digits for any integer a ledger holds (an 18-decimal coin's
# balance has ~30) with room for the fraction a division produces.
_PRECISION = 60


def _result_to_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    number = _to_number(value)
    if number is None:
        return str(value)
    if isinstance(number, int):
        return str(number)
    if isinstance(number, _Exact):
        return format(number.normalize(_EXACT_CONTEXT), "f")
    return format(number.normalize(), "f")


def evaluate_formula(formula: str, record: Mapping[str, Any]) -> str:
    """Evaluate one formula against a record; raises FormulaError on problems.

    A formula over whole numbers only is an integer formula and its result
    is rounded half-up once (see the module docstring). Whatever goes wrong
    inside is a FormulaError (an Exception, not a BaseException: Ctrl-C
    still stops it), so the caller stores a blank rather than failing.
    MemoryError is the exception: it propagates."""
    try:
        with localcontext(_CONTEXT):
            evaluator = _Evaluator(record)
            value = evaluator.eval(parse_formula(formula))
            if (isinstance(value, Decimal) and not evaluator.fractional
                    and not evaluator.explicit):
                value = int(value.to_integral_value(rounding=ROUND_HALF_UP))
            return _result_to_string(value)
    except (FormulaError, MemoryError):
        # MemoryError is the machine's state, not the formula's: the write
        # fails rather than storing a blank that hides it.
        raise
    except Exception as exc:
        raise FormulaError(f"Formula failed: {type(exc).__name__}") from exc



# ---------------------------------------------------------------------------
# Field helpers (used by object_records)
# ---------------------------------------------------------------------------


def _is_computed(field: Mapping[str, Any]) -> bool:
    return bool(field.get("computed")) or str(field.get("type") or "").lower() == "computed"


def formula_fields(fields: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        f for f in fields
        if _is_computed(f) and isinstance(f.get("formula"), str) and f["formula"].strip()
    ]


def rollup_fields(fields: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    out = []
    for f in fields:
        rollup = f.get("rollup")
        if _is_computed(f) and isinstance(rollup, Mapping):
            if rollup.get("collection") and rollup.get("fk_field") and rollup.get("op") in ROLLUP_OPS:
                out.append(f)
    return out


def apply_formulas(fields: Iterable[Mapping[str, Any]], record: dict[str, Any]) -> dict[str, Any]:
    """Return record with every formula field recomputed (rollup values on the
    record are visible to formulas -- callers apply rollups first)."""
    specs = formula_fields(fields)
    if not specs:
        return record
    out = dict(record)
    for field in specs:
        name = field["name"]
        try:
            out[name] = evaluate_formula(field["formula"], out)
        except FormulaError:
            out[name] = ""
    return out


def compute_rollup(rollup: Mapping[str, Any], children: list[Mapping[str, Any]]) -> str:
    """Aggregate child rows per the rollup spec; returns the stored string.

    A child value is read with _to_number, so it has the formula's bounds
    (a text past them is skipped like any other text), in the evaluator's
    decimal context. Nothing here is expected to raise; if anything does,
    the rollup stores a blank rather than failing the child's write."""
    try:
        with localcontext(_CONTEXT):
            return _compute_rollup(rollup, children)
    except MemoryError:
        raise
    except Exception:
        return ""


def _compute_rollup(rollup: Mapping[str, Any], children: list[Mapping[str, Any]]) -> str:
    where = rollup.get("where")
    if isinstance(where, Mapping) and where:
        children = [
            c for c in children
            if all(str(c.get(k, "")) == str(v) for k, v in where.items())
        ]
    op = rollup["op"]
    if op == "count":
        return str(len(children))
    values = []
    for child in children:
        number = _to_number(child.get(rollup.get("field", ""), ""))
        if number is not None:
            values.append(number)
    if not values:
        return "0" if op == "sum" else ""
    if op == "sum":
        return _result_to_string(sum(values))
    if op == "min":
        return _result_to_string(min(values))
    if op == "max":
        return _result_to_string(max(values))
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return _result_to_string(Decimal(sum(values)) / Decimal(len(values)))
