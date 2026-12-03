"""Guard: a network route writes a record only through the write path.

Every security defect found in the record routes in one week of November
2026 was a check that one route forgot, ran in a different order, or ran
outside the lock. docs/dron-write-semantics.md now states the steps of a
create, an update and a delete; object_server runs them in one function per
operation (_gated_create, _gated_update, _gated_delete), and every route
that creates, updates or deletes a record for a caller calls one of them.

THE RULE (object_server.py is parsed with ``ast``): a call to
``object_records.create_collection_record``, ``update_collection_record``
or ``delete_collection_record`` is allowed inside the three gated functions
and nowhere else in object_server.py, unless the call carries, on its line
or on a comment line directly above it, an exemption::

    # write-path: <reason>

The reason is a plain sentence a reviewer checks against the code around it:
a server-authored write with no caller's values in it (analytics, the chat
history the server keeps), or a route whose own rule is the only gate by
design (record_shares has no policy rules; the share route is its gate).
Those writes are storage writers in the sense of S55 and skip every gate.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "object_server.py"

GATED = frozenset({"_gated_create", "_gated_update", "_gated_delete"})
WRITERS = frozenset({
    "create_collection_record",
    "update_collection_record",
    "delete_collection_record",
})
EXEMPT_RE = re.compile(r"#\s*write-path:\s*(?P<reason>\S.*?)\s*$")
MIN_REASON_WORDS = 3


def _tree_and_lines(source: str):
    return ast.parse(source), source.splitlines()


def _enclosing_functions(tree: ast.Module) -> dict[int, str]:
    """id(node) -> name of the top-level function it sits in."""
    owner: dict[int, str] = {}
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(top):
                owner[id(node)] = top.name
    return owner


def _exemption(lines: list[str], node: ast.Call) -> str | None:
    """The exemption reason on the call's line, or on the comment lines
    directly above the statement it starts."""
    first = node.lineno - 1
    match = EXEMPT_RE.search(lines[first])
    if match:
        return match.group("reason")
    above = first - 1
    while above >= 0 and lines[above].strip().startswith("#"):
        match = EXEMPT_RE.search(lines[above])
        if match:
            return match.group("reason")
        above -= 1
    return None


def unguarded_writes(source: str) -> list[str]:
    """Each direct write outside the gated functions without an exemption,
    as 'line N in function: call'."""
    tree, lines = _tree_and_lines(source)
    owner = _enclosing_functions(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "object_records":
            for alias in node.names:
                if alias.name in WRITERS or alias.name == "*":
                    problems.append(f"line {node.lineno}: imports object_records.{alias.name} by name")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "object_records" and alias.asname:
                    problems.append(f"line {node.lineno}: imports object_records as {alias.asname}")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in WRITERS
                and isinstance(func.value, ast.Name) and func.value.id == "object_records"):
            continue
        where = owner.get(id(node), "<module>")
        if where in GATED:
            continue
        reason = _exemption(lines, node)
        if reason is not None and len(reason.split()) >= MIN_REASON_WORDS:
            continue
        problems.append(f"line {node.lineno} in {where}: object_records.{func.attr}")
    return sorted(problems, key=lambda text: int(text.split()[1].rstrip(":")))


def test_no_route_writes_a_record_around_the_write_path():
    problems = unguarded_writes(SERVER.read_text(encoding="utf-8"))
    assert not problems, (
        "object_server.py writes a record outside _gated_create/_gated_update/"
        "_gated_delete:\n  " + "\n  ".join(problems) + "\n"
        "A write a caller asks for goes through the gated function for its "
        "operation (docs/dron-write-semantics.md). A server-authored write "
        "says why on its line or the comment line above:\n"
        "    # write-path: <reason a reviewer can check>"
    )


def test_each_operation_has_its_gated_function_and_it_writes():
    tree, _ = _tree_and_lines(SERVER.read_text(encoding="utf-8"))
    owner = _enclosing_functions(tree)
    writes: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in WRITERS):
            writes.setdefault(owner.get(id(node), "<module>"), set()).add(node.func.attr)
    assert writes.get("_gated_create") == {"create_collection_record"}
    assert writes.get("_gated_update") == {"update_collection_record"}
    assert writes.get("_gated_delete") == {"delete_collection_record"}


def test_the_guard_catches_a_route_that_writes_directly():
    """The rule itself: a direct write in a handler fails, an exempted one
    with a reason passes, a bare exemption does not."""
    bad = (
        "import object_records\n"
        "async def _handle_thing(send, headers):\n"
        "    object_records.update_collection_record('c', 'id', {}, base_dir='.')\n"
    )
    assert unguarded_writes(bad) == ["line 3 in _handle_thing: object_records.update_collection_record"]
    exempted = (
        "import object_records\n"
        "def _bookkeeping():\n"
        "    # write-path: server-authored row, no caller values\n"
        "    object_records.create_collection_record('c', {}, base_dir='.')\n"
    )
    assert unguarded_writes(exempted) == []
    too_short = exempted.replace("server-authored row, no caller values", "fine")
    assert unguarded_writes(too_short) == ["line 4 in _bookkeeping: object_records.create_collection_record"]
    aliased = "from object_records import delete_collection_record\n"
    assert unguarded_writes(aliased) == ["line 1: imports object_records.delete_collection_record by name"]
    gated = (
        "import object_records\n"
        "async def _gated_delete(headers):\n"
        "    return lambda: object_records.delete_collection_record('c', 'id', base_dir='.')\n"
    )
    assert unguarded_writes(gated) == []
