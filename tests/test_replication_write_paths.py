"""The static pin behind the replication journal (replication plan, section 2,
"How a test proves no path is missed", item 2).

Bytes reach a records file through two functions,
object_records._write_collection_records and _append_records_rows, plus a few
raw-byte paths. This walks the source (the server modules, scripts and every
package object) and pins:

  * every function that calls one of the two writers;
  * every function that names a records file or the device-token file
    ("records.tsv", RECORDS_FILE, "device_tokens.tsv", DEVICE_TOKENS_FILE);
  * every function outside the owning modules that asks for a records file's
    path (collection_records_file, device_tokens_path);
  * inside object_records.py, which owns those paths and so is not held to
    the item above, every function that makes a raw write call (open for
    writing, os.write, replace, truncate, unlink, write_bytes, ...);
  * the device-token store's one writer, object_device_tokens._write_rows
    (rows 13-14): every function that calls it, and every raw write call
    inside object_device_tokens.py, by function.

A new entry fails this test until it is looked at and added below with what
it does: journalled, physical only, a read, or a raw write that is handled.
The runtime tripwire (object_replication_journal.assert_covered) catches a
writer that forgets the journal; this catches a writer that goes around the
two functions.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

WRITERS = {"_write_collection_records", "_append_records_rows"}
NAMES = {"RECORDS_FILE", "DEVICE_TOKENS_FILE", "USER_FILES_RECORDS_MEMBER"}
LITERALS = ("records.tsv", "device_tokens.tsv")
PATH_HELPERS = {"collection_records_file", "device_tokens_path"}
PATH_HELPER_OWNERS = {"object_records.py", "object_device_tokens.py"}

# (function, writer) -> what it is (plan table row).
PINNED_WRITERS = {
    ("object_records.py:_persist_write", "_append_records_rows"): "rows 1-3: inside the entry",
    ("object_records.py:_persist_write", "_write_collection_records"): "rows 1-3, 9: inside the entry",
    ("object_records.py:compact_collection", "_write_collection_records"): "row 9: physical_only",
    ("object_records.py:prune_collection_records", "_write_collection_records"): "row 8: prune entries",
    ("object_replication_journal.py:replay_into", "_write_collection_records"): "replay: applying",
    ("object_records.py:_apply_rewrite", "_write_collection_records"):
        "a follower storing the primary's prune or snapshot: applying",
}

# function -> what it does with the file.
PINNED_MENTIONS = {
    "object_backup.py:<module>": "constants",
    "object_backup.py:_ReplicationRestoreGuard.collection": "row 11: restore bumps the epoch",
    "object_backup.py:_missing_file_bytes": "read",
    "object_backup.py:_replicated_changes": "read: a restore's refusal before it changes a file",
    "object_backup.py:main": "read (restore --preview)",
    "object_backup.py:read_backup_member": "read",
    "object_backup.py:verify_runtime_backup": "read",
    "object_backup_index.py:_live_records_tsv": "read",
    "object_backup_index.py:_parse_append_tsv_by_id": "read",
    "object_backup_index.py:_parse_tsv_by_id": "read",
    "object_backup_index.py:_records_tsv_member": "read",
    "object_backup_schedule.py:<module>": "docstring",
    "object_backup_schedule.py:_capture_collection_pair": "read (snapshot)",
    "object_backup_schedule.py:_collections_with_records": "read",
    "object_backup_schedule.py:_missing_file_bytes": "read",
    "object_backup_schedule.py:create_snapshot": "read",
    "object_collections.py:<module>": "constant",
    "object_collections.py:_iter_record_collections": "read",
    "object_collections.py:is_known_collection": "read",
    "object_device_tokens.py:<module>": "constant (rows 13-14)",
    "object_device_tokens.py:device_tokens_path": "path helper",
    "object_packages.py:_attribute_seed_records": "docstring",
    "object_packages.py:_seed_change": "read",
    "object_packages.py:install_package": "row 10: seed copy, journalled when replicated",
    "object_records.py:<module>": "constants",
    "object_records.py:_append_oidx_lines": "sidecar comment",
    "object_records.py:_load_oidx": "sidecar comment",
    "object_records.py:_load_oidx_body": "sidecar comment",
    "object_records.py:_no_link_below_root": "path check",
    "object_records.py:_oidx_get_row": "read",
    "object_records.py:_parse_records_file": "read",
    "object_records.py:_records_header_length": "read",
    "object_records.py:_repair_torn_tail": "row 12: drops an uncommitted row; no entry",
    "object_records.py:_repair_torn_tail_lines": "sidecar",
    "object_records.py:_scan_append_rows_for_offsets": "read",
    "object_records.py:append_collection_stats": "read",
    "object_records.py:collection_records_file": "path helper",
    "object_records.py:iter_record_collections": "read",
    "object_records.py:list_append_collection_stats": "read",
    "object_server.py:_record_package_restore_history": "history after a restore (row 11)",
    "object_server.py:_webdav_folder_modified": "read (stat)",
}

# object_records.py: function -> its raw write calls, and what they write.
RAW_WRITE_CALLS = {"write_bytes", "write_text", "replace", "rename", "write", "writelines",
                   "ftruncate", "truncate", "move", "copyfile", "copy", "copy2", "unlink",
                   "remove", "link", "symlink_to", "rmtree", "mkstemp", "NamedTemporaryFile",
                   "fdopen"}
PINNED_RAW_WRITES = {
    "_acquire_check_lock": ({"open:a"}, "a check lock file"),
    "_append_oidx_lines": ({"open:a", "writelines"}, "the offset index sidecar"),
    "_append_records_rows": ({"open:a"}, "one of the two writers"),
    "_apply_auto_created_at": ({"replace"}, "str.replace, no file"),
    "_parse_datetime": ({"replace"}, "str.replace, no file"),
    "_discard_oidx": ({"unlink"}, "the offset index sidecar"),
    "_record_rev_key": ({"open:os", "write", "link", "unlink"}, "the rev key file"),
    "_records_file_lock": ({"open:a"}, "the lock file"),
    "_repair_torn_tail": ({"open:rb+", "truncate"}, "row 12: drops an uncommitted row"),
    "_repair_torn_tail_lines": ({"open:rb+", "truncate"}, "a sidecar's torn tail"),
    "_write_collection_records": ({"open:w", "replace", "unlink"}, "one of the two writers"),
    "_write_oidx_file": ({"open:w", "replace", "unlink", "write", "writelines"},
                         "the offset index sidecar"),
    "write_seed_file_journalled": ({"write_bytes", "unlink"}, "a staging copy (parsed, removed)"),
}

# The token store's writer (rows 13-14): (function) -> what it is.
TOKEN_WRITER = "_write_rows"
TOKEN_MODULE = "object_device_tokens.py"
PINNED_TOKEN_WRITERS = {
    "object_device_tokens.py:_journalled_write": "rows 13: issue/revoke, inside the entry",
    "object_device_tokens.py:_touch": "row 14: last_used_at, local only (physical_only)",
    "object_device_tokens.py:write_replayed_rows": "replay: applying",
    "object_device_tokens.py:apply_replicated_token": "a follower storing an entry: applying",
    "object_device_tokens.py:replace_replicated_rows": "a follower's reseed: applying",
}
PINNED_TOKEN_RAW_WRITES = {
    "_format_timestamp": ({"replace"}, "str.replace, no file"),
    "_parse_timestamp": ({"replace"}, "str.replace, no file"),
    "_touch": ({"replace"}, "dataclasses.replace, no file"),
    "issue_token": ({"replace"}, "dataclasses.replace, no file"),
    "revoke_token": ({"replace"}, "dataclasses.replace, no file"),
    "revoke_where": ({"replace"}, "dataclasses.replace, no file (writes via _journalled_write)"),
    "_write_lock": ({"open:os"}, "the lock file"),
    "_write_rows": ({"mkstemp", "fdopen", "replace", "unlink"}, "the writer (tripwired)"),
}

PINNED_PATH_CALLERS = {
    "object_replication_journal.py:replay_into": "replay into another directory",
    "object_replication_journal.py:collection_digest": "read",
    "object_replication.py:_make_durable": "fsync only: a follower's rows before its position",
    "object_replication.py:local_data_streams": "read: does the box hold rows before following",
    "object_replication.py:_rows_removed_by": "read: the rows a prune entry of an open batch "
                                             "removes, kept to undo it at promotion",
    "object_replication.py:_keep_replicated_files": "read: copied aside before a forced rejoin's "
                                                    "reseed",
    "object_server.py:_require_healthy_dns_names": "read: checks dns_names is intact before trusting it",
}


def _sources() -> list[Path]:
    found = list(ROOT.glob("*.py")) + list(ROOT.glob("scripts/*.py"))
    for tree in ("packages", "packages-private", "dron"):
        found += list((ROOT / tree).glob("**/*.py"))
    return sorted(path for path in found if "__pycache__" not in path.parts)


class _Scan(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.stack: list[str] = []
        self.writers: set[tuple[str, str]] = set()
        self.mentions: set[str] = set()
        self.path_callers: set[str] = set()
        self.raw: set[tuple[str, str]] = set()
        self.token_writers: set[str] = set()

    def _where(self) -> str:
        return f"{self.module}:{'.'.join(self.stack) or '<module>'}"

    def _scoped(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in RAW_WRITE_CALLS:
            self.raw.add((".".join(self.stack) or "<module>", name))
        if name == "open":
            mode = _open_mode(node)
            if mode is not None:
                self.raw.add((".".join(self.stack) or "<module>", f"open:{mode}"))
        if name in WRITERS:
            self.writers.add((self._where(), name))
        if name == TOKEN_WRITER and (
                (self.module == TOKEN_MODULE and isinstance(func, ast.Name))
                or (isinstance(func, ast.Attribute)
                    and getattr(func.value, "id", None) == "object_device_tokens")):
            self.token_writers.add(self._where())
        if name in PATH_HELPERS and self.module not in PATH_HELPER_OWNERS:
            self.path_callers.add(self._where())
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and any(text in node.value for text in LITERALS):
            self.mentions.add(self._where())

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in NAMES:
            self.mentions.add(self._where())

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in NAMES:
            self.mentions.add(self._where())
        self.generic_visit(node)


def _open_mode(node: ast.Call) -> str | None:
    """The mode of an open() call when it may write ("?" when not a
    literal; "os" for os.open), else None."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "open" and getattr(func.value, "id", None) == "os":
        return "os"
    mode: object = "r"
    position = 0 if isinstance(func, ast.Attribute) and getattr(func.value, "id", None) != "builtins" else 1
    if len(node.args) > position:
        argument = node.args[position]
        mode = argument.value if isinstance(argument, ast.Constant) else "?"
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value.value if isinstance(keyword.value, ast.Constant) else "?"
    if not isinstance(mode, str):
        return "?"
    return mode if any(flag in mode for flag in "wax+?") else None


def _scan() -> _Scan:
    total = _Scan("")
    for path in _sources():
        scan = _Scan(path.relative_to(ROOT).as_posix())
        scan.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        total.writers |= scan.writers
        total.mentions |= scan.mentions
        total.path_callers |= scan.path_callers
        total.token_writers |= scan.token_writers
    return total


def test_the_two_record_writers_have_exactly_the_pinned_callers():
    assert _scan().writers == set(PINNED_WRITERS)


def test_records_and_token_files_are_named_only_where_pinned():
    assert _scan().mentions == set(PINNED_MENTIONS)


def test_records_file_paths_are_asked_for_only_where_pinned():
    assert _scan().path_callers == set(PINNED_PATH_CALLERS)


def test_raw_writes_inside_object_records_are_pinned_by_function():
    """object_records.py may ask for records paths anywhere; what it may not
    do is write a file outside the functions named here."""
    path = ROOT / "object_records.py"
    scan = _Scan("object_records.py")
    scan.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    found: dict[str, set[str]] = {}
    for function, call in scan.raw:
        found.setdefault(function, set()).add(call)
    assert found == {name: calls for name, (calls, _what) in PINNED_RAW_WRITES.items()}


def test_the_raw_write_scan_sees_a_new_raw_write():
    scan = _Scan("object_records.py")
    scan.visit(ast.parse(
        "def sneaky(path):\n"
        "    with open(path, 'a') as handle:\n"
        "        handle.write('x')\n"
        "def fine(path):\n"
        "    return path.open().read()\n"))
    assert scan.raw == {("sneaky", "open:a"), ("sneaky", "write")}


def test_the_scan_sees_what_it_should():
    """A scan that finds nothing would pass the pins above vacuously."""
    sources = {path.relative_to(ROOT).as_posix() for path in _sources()}
    assert {"object_records.py", "object_packages.py", "object_backup.py",
            "object_server.py"} <= sources
    assert any(name.startswith("packages/") for name in sources)


def test_the_token_writer_has_exactly_the_pinned_callers():
    assert _scan().token_writers == set(PINNED_TOKEN_WRITERS)


def test_raw_writes_inside_the_token_store_are_pinned_by_function():
    path = ROOT / TOKEN_MODULE
    scan = _Scan(TOKEN_MODULE)
    scan.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    found: dict[str, set[str]] = {}
    for function, call in scan.raw:
        found.setdefault(function, set()).add(call)
    assert found == {name: calls for name, (calls, _what) in PINNED_TOKEN_RAW_WRITES.items()}


def test_the_token_writer_scan_sees_a_new_caller():
    scan = _Scan("object_server.py")
    scan.visit(ast.parse("def sneaky(p, rows):\n    object_device_tokens._write_rows(p, rows)\n"))
    assert scan.token_writers == {"object_server.py:sneaky"}
