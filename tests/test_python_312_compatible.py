"""Every .py in the repository still parses, and imports, on Python 3.12.

pyproject.toml says ``requires-python = ">=3.12"`` and CI runs 3.12, 3.14 and
3.14t, but the local interpreter is often newer, and newer accepts syntax and
standard-library names 3.12 rejects. This suite checks the code, not the
interpreter running it:

- Statement syntax newer than 3.12 is found in the AST (``except A, B:``
  without parentheses, t-strings, ``lazy import``). Below 3.14 the file is
  simply compiled, which is the real check.
- Standard-library names added after 3.12 are a denylist. It is not every new
  name, only ones plausible here; extend it when one bites. A name used under
  a version check needs an allowance below, with the reason.

Walks every .py under the repository root except hidden directories
(.git, .venv*, .claude, caches), build output and __pycache__. One
tokenizer pass per file, and an AST parse only for the few files whose
tokens mention a denylisted name or newer syntax.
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
    "annotationlib": "3.14", "compression": "3.14", "string.templatelib": "3.14",
    "concurrent.interpreters": "3.14",
}
NEW_NAMES = {
    ("typing", "TypeIs"): "3.13", ("typing", "ReadOnly"): "3.13",
    ("warnings", "deprecated"): "3.13", ("copy", "replace"): "3.13",
    ("os", "process_cpu_count"): "3.13", ("glob", "translate"): "3.13",
    ("base64", "z85encode"): "3.13", ("base64", "z85decode"): "3.13",
    ("uuid", "uuid6"): "3.14", ("uuid", "uuid7"): "3.14", ("uuid", "uuid8"): "3.14",
}
NEW_BUILTINS = {"PythonFinalizationError": "3.13"}
# Path methods: an attribute call with this name is reported (ast.walk and
# os.walk are told apart by their receiver).
NEW_PATH_METHODS = {"from_uri": "3.13", "full_match": "3.13"}
NOT_PATH_RECEIVERS = {"ast", "os"}

# (relative path, name) -> why it is safe there.
ALLOWED: dict[tuple[str, str], str] = {}


def python_files() -> list[Path]:
    found = []
    for directory, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d not in SKIP_DIRS and not d.endswith(".egg-info")]
        found += [Path(directory, name) for name in files if name.endswith(".py")]
    return sorted(found)


_TSTRING_START = getattr(tokenize, "TSTRING_START", -1)  # 3.14+
_OPENERS, _CLOSERS = set("([{"), set(")]}")


def _name_parts(dotted: str) -> set[str]:
    return set(dotted.split("."))


# A file needs the AST check only if its NAME tokens include every part of
# some denylisted name, or its tokens show newer statement syntax. Parsing
# every file is most of this test's time; the tokens are already in hand.
_NAME_TRIGGERS = (
    [_name_parts(base) | {attr} for base, attr in NEW_NAMES]
    + [_name_parts(module) for module in NEW_MODULES]
    + [{name} for name in NEW_BUILTINS]
    + [{name} for name in NEW_PATH_METHODS]
)


def needs_ast(source: str) -> bool:
    """One tokenizer pass: whether the AST check must run."""
    names: set[str] = set()
    newer_syntax = False
    previous: list[tokenize.TokenInfo] = []  # the last significant token
    line_start = last_was_line_start = True
    depth = 0
    except_depth = None  # bracket depth of an open `except` clause, until its ':'
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        kind, text = token.type, token.string
        if kind == tokenize.NAME:
            names.add(text)
        if kind not in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
            last = previous[-1] if previous else None
            if kind == _TSTRING_START:
                newer_syntax = True
            elif (last is not None and last.type == tokenize.NAME and kind == tokenize.NAME
                  and last.string == "lazy" and text in ("import", "from") and last_was_line_start):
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
            previous = [token]
        elif kind in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            line_start = True
    return newer_syntax or any(trigger <= names for trigger in _NAME_TRIGGERS)


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def ast_problems(source: str) -> list[tuple[int, str]]:
    problems = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)  # invalid escapes are another test's business
        tree = ast.parse(source)
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        kind = type(node).__name__
        if kind == "TemplateStr":
            problems.append((line, "t-string (3.14)"))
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


def problems_in(source: str) -> list[tuple[int, str]]:
    if sys.version_info < (3, 14):
        try:
            compile(source, "<checked>", "exec", dont_inherit=True)
        except SyntaxError as exc:
            return [(exc.lineno or 0, f"SyntaxError: {exc.msg}")]
    return ast_problems(source) if needs_ast(source) else []


def test_every_python_file_parses_and_imports_on_python_3_12():
    files = python_files()
    assert len(files) > 400, f"the walk found only {len(files)} files; is ROOT right? ({ROOT})"
    report = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        for line, problem in problems_in(path.read_text(encoding="utf-8")):
            name = problem.split(" (")[0]
            if (rel, name) not in ALLOWED:
                report.append(f"{rel}:{line}: {problem}")
    assert not report, ("Syntax or stdlib newer than requires-python (3.12):\n  " + "\n  ".join(report))


@pytest.mark.parametrize("source, expected", [
    ("import tomllib\nfrom itertools import batched\nfrom asyncio import TaskGroup", None),
    ("raise ExceptionGroup('x', [])\ntype X = int\ndef f[T](x: T): ...", None),
    ("import ast, os\nast.walk(t)\nos.walk('.')\np.walk()", None),
    ("from typing import TypeIs", "typing.TypeIs"),
    ("import warnings\n@warnings.deprecated('x')\ndef f(): ...", "warnings.deprecated"),
    ("import copy\ncopy.replace(x)", "copy.replace"),
    ("raise PythonFinalizationError()", "PythonFinalizationError"),
    ("p.full_match('*')", ".full_match()"),
    ("import compression.zstd", "module compression"),
    ("from datetime import timezone\ntimezone.utc", None),
])
def test_the_stdlib_check_flags_names_newer_than_3_12(source, expected):
    found = ast_problems(source)
    if expected is not None:
        assert needs_ast(source), "the token prefilter must not hide what the AST check flags"
    if expected is None:
        assert found == []
    else:
        assert any(expected in problem for _, problem in found), found


@pytest.mark.parametrize("source, expected", [
    pytest.param("try:\n pass\nexcept ValueError, KeyError:\n pass", "without parentheses",
                 marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="3.14 syntax")),
    pytest.param("x = t'{y}'", "t-string",
                 marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="3.14 syntax")),
    pytest.param("lazy import json", "lazy import",
                 marks=pytest.mark.skipif(sys.version_info < (3, 15), reason="3.15 syntax")),
])
def test_the_syntax_check_flags_statements_newer_than_3_12(source, expected):
    assert needs_ast(source), "the token prefilter must not hide what the AST check flags"
    assert any(expected in problem for _, problem in ast_problems(source))
