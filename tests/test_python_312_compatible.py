"""Every .py in the repository still parses, and imports, on Python 3.10.

pyproject.toml says ``requires-python = ">=3.10"`` and CI runs 3.10 and
3.11, but nobody here works on either: the local interpreter is 3.12 or
newer, which accepts syntax 3.10 rejects. That is how 9ea1fef shipped a
backslash inside an f-string expression (PEP 701, 3.12+) in one test
module and five modules stopped collecting on 3.10/3.11 -- red CI for a
day, found by reading the CI log, not by any local run.

So this suite checks the code, not the interpreter running it:

- On 3.12+ the tokenizer exposes f-string structure, and every f-string
  is checked for what 3.10/3.11 refuse inside a replacement field: a
  backslash, a comment, a line break in a single-quoted f-string, or a
  string reusing an enclosing f-string's quote. Below 3.12 the file is
  simply compiled, which is the real check.
- Statement syntax newer than 3.10 is found in the AST (``type X =``,
  PEP 695 generics, ``except*``, ``except A, B:`` without parentheses,
  t-strings, ``lazy import``).
- Standard-library names added after 3.10 are a denylist. It is not
  every new name, only ones plausible here; extend it when one bites.
  A name used under a version check needs an allowance below, with the
  reason.
- A few calls exist on every version but answer differently. Only the ones
  that have bitten are listed: ``Path.glob``/``rglob`` with a plain name as
  its last part (``glob(f"*/{RECORDS_FILE}")``) asks exists() before 3.12 and
  lexists() from 3.12, so a dangling symlink is listed on one and not the
  other (collections listing, red on 3.10 and 3.11 only).

Walks every .py under the repository root except hidden directories
(.git, .venv*, .claude, caches), build output and __pycache__. One
tokenizer pass per file, and an AST parse only for the few files whose
tokens mention a denylisted name or newer syntax: under two seconds for
~600 files, where parsing every file took over three.
"""

from __future__ import annotations

import ast
import io
import os
import sys
import tokenize
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {"__pycache__", "node_modules", "build", "dist", "target", "site-packages", "venv"}

NEW_MODULES = {
    "tomllib": "3.11", "wsgiref.types": "3.11", "annotationlib": "3.14",
    "compression": "3.14", "string.templatelib": "3.14", "concurrent.interpreters": "3.14",
}
NEW_NAMES = {
    ("datetime", "UTC"): "3.11",
    ("typing", "Self"): "3.11", ("typing", "Never"): "3.11", ("typing", "LiteralString"): "3.11",
    ("typing", "assert_never"): "3.11", ("typing", "assert_type"): "3.11",
    ("typing", "reveal_type"): "3.11", ("typing", "Required"): "3.11",
    ("typing", "NotRequired"): "3.11", ("typing", "TypeVarTuple"): "3.11",
    ("typing", "Unpack"): "3.11", ("typing", "dataclass_transform"): "3.11",
    ("typing", "get_overloads"): "3.11", ("typing", "override"): "3.12",
    ("typing", "TypeAliasType"): "3.12", ("typing", "TypeIs"): "3.13", ("typing", "ReadOnly"): "3.13",
    ("itertools", "batched"): "3.12",
    ("hashlib", "file_digest"): "3.11",
    ("asyncio", "TaskGroup"): "3.11", ("asyncio", "timeout"): "3.11",
    ("asyncio", "timeout_at"): "3.11", ("asyncio", "Runner"): "3.11",
    ("enum", "StrEnum"): "3.11", ("enum", "verify"): "3.11",
    ("contextlib", "chdir"): "3.11", ("operator", "call"): "3.11",
    ("math", "cbrt"): "3.11", ("math", "exp2"): "3.11", ("math", "sumprod"): "3.12",
    ("logging", "getLevelNamesMapping"): "3.11", ("logging", "getHandlerByName"): "3.12",
    ("os.path", "splitroot"): "3.12", ("sys", "monitoring"): "3.12",
    ("warnings", "deprecated"): "3.13", ("copy", "replace"): "3.13",
    ("os", "process_cpu_count"): "3.13", ("glob", "translate"): "3.13",
    ("base64", "z85encode"): "3.13", ("base64", "z85decode"): "3.13",
    ("uuid", "uuid6"): "3.14", ("uuid", "uuid7"): "3.14", ("uuid", "uuid8"): "3.14",
}
NEW_BUILTINS = {"ExceptionGroup": "3.11", "BaseExceptionGroup": "3.11", "PythonFinalizationError": "3.13"}
# Path methods: an attribute call with this name is reported (ast.walk and
# os.walk are told apart by their receiver).
NEW_PATH_METHODS = {"walk": "3.12", "with_segments": "3.12", "from_uri": "3.13", "full_match": "3.13"}
NOT_PATH_RECEIVERS = {"ast", "os"}

# (relative path, name) -> why it is safe there.
ALLOWED: dict[tuple[str, str], str] = {}
NOT_RUNTIME_CODE = ("tests/", "scripts/")
_PLAIN_TAIL_GLOB = "Path.glob() whose last part is a plain name"
_DANGLING_NOT_MADE_HERE = (
    "only a dangling symlink in the data directory differs (listed from 3.12, skipped before), "
    "and nothing here creates one; use os.scandir + os.path.lexists if that ever matters"
)
for _file in ("object_activity.py", "deployment_checks.py", "object_records.py"):
    ALLOWED[_file, _PLAIN_TAIL_GLOB] = _DANGLING_NOT_MADE_HERE


def python_files() -> list[Path]:
    found = []
    for directory, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d not in SKIP_DIRS and not d.endswith(".egg-info")]
        found += [Path(directory, name) for name in files if name.endswith(".py")]
    return sorted(found)


def _delimiter(token_text: str) -> str:
    body = token_text.lstrip("rRbBfFuUtT")
    return body[:3] if body[:3] in ('"""', "'''") else body[:1]


_FSTRING_START = getattr(tokenize, "FSTRING_START", -1)  # 3.12+
_FSTRING_END = getattr(tokenize, "FSTRING_END", -1)
_TSTRING_START = getattr(tokenize, "TSTRING_START", -1)  # 3.14+
_OPENERS, _CLOSERS = set("([{"), set(")]}")


def _name_parts(dotted: str) -> set[str]:
    return set(dotted.split("."))


# A file needs the AST check only if its NAME tokens include every part of
# some denylisted name (``datetime`` AND ``UTC``), or its tokens show newer
# statement syntax. Parsing every file is three quarters of this test's time;
# the tokens are already in hand.
_NAME_TRIGGERS = (
    [_name_parts(base) | {attr} for base, attr in NEW_NAMES]
    + [_name_parts(module) for module in NEW_MODULES]
    + [{name} for name in NEW_BUILTINS]
    + [{name} for name in NEW_PATH_METHODS]
    + [{"glob"}, {"rglob"}]
)


def scan_tokens(source: str) -> tuple[list[tuple[int, str]], bool]:
    """One tokenizer pass: (f-string problems, whether the AST check must run).

    F-string problems are what 3.10/3.11 refuse inside a replacement field;
    finding them needs the 3.12 tokenizer, which splits f-strings into
    FSTRING_START/MIDDLE/END (an older tokenizer reports none, and the
    caller compiles the file instead)."""
    problems = []
    stack: list[list] = []  # one [delimiter, open-brace depth] per enclosing f-string
    names: set[str] = set()
    newer_syntax = False
    previous: list[tokenize.TokenInfo] = []  # the last two significant tokens
    line_start = last_was_line_start = True
    depth = 0
    except_depth = None  # bracket depth of an open `except` clause, until its ':'
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        kind, text = token.type, token.string
        if kind == tokenize.NAME:
            names.add(text)
        if kind not in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
            last = previous[-1] if previous else None
            before = previous[-2] if len(previous) > 1 else None
            if kind == _TSTRING_START:
                newer_syntax = True
            elif last is not None and last.string == "except" and text == "*":
                newer_syntax = True
            elif text == "[" and before is not None and before.string in ("def", "class") and last.type == tokenize.NAME:
                newer_syntax = True
            elif (last is not None and last.type == tokenize.NAME and kind == tokenize.NAME
                  and ((last.string == "type") or (last.string == "lazy" and text in ("import", "from")))
                  and last_was_line_start):
                newer_syntax = True
            if kind == tokenize.OP and text in _OPENERS:
                depth += 1
            elif kind == tokenize.OP and text in _CLOSERS:
                depth -= 1
            if text == "except" and kind == tokenize.NAME:
                except_depth = depth
            elif except_depth is not None and depth == except_depth and text in (",", ":"):
                newer_syntax = newer_syntax or text == ","
                except_depth = None
            last_was_line_start = line_start
            line_start = False
            previous = (previous + [token])[-2:]
        elif kind in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            line_start = True
        in_field = [delimiter for delimiter, depth_ in stack if depth_ > 0]
        if kind == _FSTRING_START:
            if _delimiter(token.string) in in_field:
                problems.append((token.start[0], "nested f-string reuses an enclosing f-string's quote"))
            stack.append([_delimiter(token.string), 0])
            continue
        if kind == _FSTRING_END:
            stack.pop()
            continue
        if not stack:
            continue
        if kind == tokenize.OP and text == "{":
            stack[-1][1] += 1
        elif kind == tokenize.OP and text == "}":
            stack[-1][1] -= 1
        if not in_field:
            continue
        if "\\" in text:
            problems.append((token.start[0], "backslash inside an f-string expression"))
        if kind == tokenize.STRING and _delimiter(text) in in_field:
            problems.append((token.start[0], "string reuses the enclosing f-string's quote"))
        if kind == tokenize.COMMENT:
            problems.append((token.start[0], "comment inside an f-string expression"))
        if kind in (tokenize.NL, tokenize.NEWLINE) and any(len(d) == 1 for d in in_field):
            problems.append((token.start[0], "line break inside a single-quoted f-string expression"))
    needs_ast = newer_syntax or any(trigger <= names for trigger in _NAME_TRIGGERS)
    return problems, needs_ast


def fstring_problems(source: str) -> list[tuple[int, str]]:
    return scan_tokens(source)[0]


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _has_plain_tail_glob(call: ast.Call) -> bool:
    """``x.glob(pattern)`` / ``x.rglob(pattern)`` on a Path (not the glob
    module) where the pattern is a literal or f-string whose last part has no
    wildcard. A part that is only a formatted value counts as a plain name."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in ("glob", "rglob") and call.args):
        return False
    if _dotted(func.value) == "glob":  # glob.glob() takes lexists() on every version
        return False
    pattern, text = call.args[0], ""
    if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
        text = pattern.value
    elif isinstance(pattern, ast.JoinedStr):
        for part in pattern.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                text += part.value
            elif isinstance(part, ast.FormattedValue):
                text += "\0"
            else:
                return False
    else:
        return False  # a name or a call: not decidable here
    tail = text.rsplit("/", 1)[-1]
    return bool(tail) and not any(char in tail for char in "*?[")


def ast_problems(source: str) -> list[tuple[int, str]]:
    problems = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)  # invalid escapes are another test's business
        tree = ast.parse(source)
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        kind = type(node).__name__
        if kind in ("TryStar", "TypeAlias", "TemplateStr"):
            problems.append((line, {"TryStar": "except* (3.11)", "TypeAlias": "type statement (3.12)",
                                    "TemplateStr": "t-string (3.14)"}[kind]))
        elif getattr(node, "type_params", None):
            problems.append((line, "PEP 695 type parameters (3.12)"))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if getattr(node, "is_lazy", 0):
                problems.append((line, "lazy import (3.15)"))
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                names = [module] + [f"{module}.{a.name}" for a in node.names]
                for alias in node.names:
                    if (module, alias.name) in NEW_NAMES:
                        problems.append((line, f"{module}.{alias.name} ({NEW_NAMES[module, alias.name]})"))
            else:
                names = [alias.name for alias in node.names]
            for name in names:
                for new, version in NEW_MODULES.items():
                    if name == new or name.startswith(new + "."):
                        problems.append((line, f"module {new} ({version})"))
        elif isinstance(node, ast.Call) and _has_plain_tail_glob(node):
            problems.append((line, f"{_PLAIN_TAIL_GLOB} (exists() before 3.12, lexists() from 3.12)"))
        elif isinstance(node, ast.Attribute):
            base = _dotted(node.value)
            if (base, node.attr) in NEW_NAMES:
                problems.append((line, f"{base}.{node.attr} ({NEW_NAMES[base, node.attr]})"))
            elif node.attr in NEW_PATH_METHODS and base not in NOT_PATH_RECEIVERS:
                problems.append((line, f".{node.attr}() on a Path ({NEW_PATH_METHODS[node.attr]})"))
        elif isinstance(node, ast.Name) and node.id in NEW_BUILTINS:
            problems.append((line, f"builtin {node.id} ({NEW_BUILTINS[node.id]})"))
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Tuple):
            if not (ast.get_source_segment(source, node.type) or "(").startswith("("):
                problems.append((line, "except A, B: without parentheses (3.14)"))
    return problems


def needs_ast(source: str) -> bool:
    return scan_tokens(source)[1]


def problems_in(source: str) -> list[tuple[int, str]]:
    if sys.version_info < (3, 12):
        try:
            compile(source, "<checked>", "exec", dont_inherit=True)
        except SyntaxError as exc:
            return [(exc.lineno or 0, f"SyntaxError: {exc.msg}")]
    found, parse = scan_tokens(source)
    if parse:
        found += ast_problems(source)
    return found


def test_every_python_file_parses_and_imports_on_python_3_10():
    files = python_files()
    assert len(files) > 400, f"the walk found only {len(files)} files; is ROOT right? ({ROOT})"
    report = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        for line, problem in problems_in(path.read_text(encoding="utf-8")):
            name = problem.split(" (")[0]
            if name == _PLAIN_TAIL_GLOB and rel.startswith(NOT_RUNTIME_CODE):
                continue  # they glob this repository's own files, never a data directory
            if (rel, name) not in ALLOWED:
                report.append(f"{rel}:{line}: {problem}")
    assert not report, ("Syntax or stdlib newer than requires-python (3.10):\n  " + "\n  ".join(report))


BAD = [
    ('f"{x!r:\\n}"', "backslash"),
    ('f"{chr(10).join(\'\\n\')}"', "backslash"),
    ('f"{d["k"]}"', "reuses"),
    ("f'{f'{x}'}'", "reuses"),
    ('f"""{d["k"]}"""', None),  # legal on 3.10: the triple quote is the delimiter
    ('f"{x  # note\n}"', "comment"),
    ('f"{x +\n y}"', "line break"),
    ('f"""{x +\n y}"""', None),
    ('f"{x:{w}}" + "\\n"', None),
    ('f"a\\n{x}"', None),
]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the 3.12 tokenizer is what exposes f-string fields")
@pytest.mark.parametrize("source, expected", BAD)
def test_the_fstring_check_flags_what_3_10_refuses_and_nothing_else(source, expected):
    found = fstring_problems(source + "\n")
    if expected is None:
        assert found == []
    else:
        assert any(expected in problem for _, problem in found), found


@pytest.mark.parametrize("source, expected", [
    ("from datetime import UTC", "datetime.UTC"),
    ("import datetime\ndatetime.UTC", "datetime.UTC"),
    ("import tomllib", "tomllib"),
    ("from typing import Self", "typing.Self"),
    ("import itertools\nitertools.batched([], 2)", "itertools.batched"),
    ("raise ExceptionGroup('x', [])", "ExceptionGroup"),
    ("p.walk()", ".walk()"),
    ("import ast, os\nast.walk(t)\nos.walk('.')", None),
    ('root.glob(f"*/{RECORDS_FILE}")', "plain name"),
    ('root.glob("*/records.tsv")', "plain name"),
    ('root.rglob("records.tsv")', "plain name"),
    ('root.glob("*.json")', None),
    ('root.glob("*/log-*.tsv*")', None),
    ('root.rglob("*")', None),
    ('root.glob(pattern)', None),
    ('import glob\nglob.glob("a/*/records.tsv")', None),
    ("from datetime import timezone\ntimezone.utc", None),
])
def test_the_stdlib_check_flags_names_newer_than_3_10(source, expected):
    found = ast_problems(source)
    if expected is not None:
        assert needs_ast(source), "the token prefilter must not hide what the AST check flags"
    if expected is None:
        assert found == []
    else:
        assert any(expected in problem for _, problem in found), found


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs a parser that accepts the newer syntax")
@pytest.mark.parametrize("source, expected", [
    ("type X = int", "type statement"),
    ("def f[T](x: T) -> T: return x", "PEP 695"),
    ("class C[T]: pass", "PEP 695"),
    ("try:\n pass\nexcept* ValueError:\n pass", "except*"),
    pytest.param("try:\n pass\nexcept ValueError, KeyError:\n pass", "without parentheses",
                 marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="3.14 syntax")),
    pytest.param("x = t'{y}'", "t-string",
                 marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="3.14 syntax")),
    pytest.param("lazy import json", "lazy import",
                 marks=pytest.mark.skipif(sys.version_info < (3, 15), reason="3.15 syntax")),
])
def test_the_syntax_check_flags_statements_newer_than_3_10(source, expected):
    assert needs_ast(source), "the token prefilter must not hide what the AST check flags"
    assert any(expected in problem for _, problem in ast_problems(source))
