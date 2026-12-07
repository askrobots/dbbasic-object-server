"""Guard: a page or action must not touch records without asking who is asking.

Most access bugs found in November 2026 were an object under
``packages/*/objects/site`` or ``objects/action`` that read or changed a
record straight through ``object_records`` and never asked the permission
engine. ``object_records`` gives the raw row: no rule, no row filter, no
owner check. The generic collection API asks the engine about every row; an
object that reads storage directly is the only gate in front of what it shows
or changes. The platform remembers the other rules for people; this is the
one a person has to remember, so forgetting it fails here.

THE RULE (the file is parsed with ``ast``; nothing is matched by text except
the exemption comment):

Every reference to a public ``object_records`` reader or writer in a package's
site or action object -- ``read_collection_records``, ``get_collection_record``,
``create_/update_/delete_collection_record``, ``read_collection_records_where``
and the rest of READERS / WRITERS below, through ``object_records.x``, an
alias of the module, or ``from object_records import x`` -- must be one of:

1. DECIDED THROUGH object_access. The file asks the permission engine about
   THAT collection, through an ``Access`` (a name assigned from
   ``object_access.Access(...)``, a parameter called ``access`` or annotated
   as one; a plain dict's ``.get`` is not an ask): ``.get(collection, id)``,
   ``.can(action, collection, record)``, ``.visible(collection, rows)`` or
   ``.reads_every_row(collection)`` somewhere in the same file. The
   collection is the call's first argument, compared as a string literal
   (module-level ``NAME = "literal"`` constants are resolved) or, when it is
   a variable, as the same expression text. Asking about ``orders`` does not
   cover a read of ``order_lines``: each collection the object touches needs
   its own question, or its own exemption. The test checks that the file
   asks, not that the answer is used or that it comes first; reading the
   diff for that is still a person's job.

2. EXEMPT, with a comment on the call's line or on a comment line directly
   above it (for a call that spans lines: anywhere from the line above the
   statement to the end of the first argument)::

       # access: <reason>

   The reason is a plain sentence a reviewer can check against the code
   around it. Reasons that name a fact the repository can state are CHECKED,
   so they cannot rot into a lie:

   - ``# access: admin-only object (execute grant role:admin)`` -- the
     object's id (from its package manifest) must have no ``execute`` allow
     rule across ``packages/*/permissions/rules.json`` for anyone but
     ``role:admin``. With no grant at all the engine refuses everybody but
     an admin, which is also admin-only. A page the engine refuses to
     everybody else decides who may reach it for every call in it.
   - ``# access: role-only object (execute grant role:manager)`` -- at
     least one ``execute`` allow rule, and every one of them for a
     ``role:*`` principal (never ``registered`` or ``public``).
   - ``# access: public <what>`` (``public catalog``) -- the collection must
     be a literal and some rule must allow ``public`` to read it. Reads only.

   Other reasons are accepted as free text of at least two words, for
   example ``box configuration`` (an ``app_settings`` read), ``system write
   after access check above`` (the record being written was just read through
   Access, or the caller was refused earlier), ``caller's own row, keyed by
   identity``, or ``in-process job, no request subject``. A reviewer is
   expected to refuse a reason the code around it does not back. A
   hand-written ``owner_id == user_id`` filter is exempt only where it is
   strictly tighter than the engine (the caller's own rows and nothing
   else); the ones that let a blank-owner row through were the bugs, and use
   ``Access`` now (docs/permissions-model.md, "The guard test").

Not scanned: ``objects/system``, ``hook`` and ``webhook`` objects (they run
for the platform or an event, not for a person's request), and helper
modules at the repository root that read records for a caller (object_stock,
object_wallet, object_cart ...). A helper that takes the request's caller is
the helper's contract to document; an object that calls one still needs to
decide access for the collection it passes.

REQUIRE RULES (DRON 0.3) make the exemptions that act for a person untrue
as written: a require may fence a person out of some of their OWN rows, a
role out of rows it reads, a guest out of rows a capability link reaches. So,
checked here mechanically, whatever the reason's wording:

3. Every exempted create or update passes ``row_check=access.row_check(
   action, collection)`` on THAT call (storage asks it of the final row under
   its lock), except under ``admin-only`` (an admin passes every require).
   Every exempted read or delete applies the caller's require rules to that
   collection in the same file -- ``access.fenced(collection, rows)``,
   ``access.fenced_row(collection, row)``, ``access.within_requires(action,
   collection, row)``, an Access ask, or ``object_corrections.denied_by_rule
   (access, action, collection, row)`` -- except under the short checked
   list: ``admin-only``, ``public`` (reads only) and ``box configuration`` of
   BOX_CONFIGURATION (reads only). A delete passes only when its function
   asks ``access.refuse_if_fenced(collection, rows, "delete")`` first, or
   under ``# access: rollback: <id> was created by this request`` where
   <id> is what a create of that collection with a row check in the same
   file wrote (a create elsewhere in the file no longer covers every delete).
4. A create or update decided through object_access (rule 1) must pass the
   same ``row_check=``: its ``can("update", collection, stored_row)`` judged
   the row BEFORE the change, and the row after it must still be inside
   every fence.
5. GATE EVIDENCE. A read that feeds a ceiling, limit, "already done" check,
   capacity, number allocation or balance carries ``# access: gate evidence
   (unfenced; refuses if any row is fenced)``: it may not be wrapped in
   ``fenced`` / ``fenced_row``, and its top-level function must call
   ``access.refuse_if_fenced`` on that collection. ``GATE_FUNCTIONS`` names
   the gates found in review; none of them, nor a function of its file it
   calls, may fence a read, and each must refuse.
5b. SHARED COUNT. A read whose rows only decide a yes/no about a shared
   resource (a promotion's use cap, a pickup window's places) carries
   ``# access: shared count (unfenced; never refuses; none of its rows is
   returned)``: not fenced, no ``refuse_if_fenced`` on it in its function,
   and (best effort) no name holding its rows in what that function
   returns. ``SHARED_COUNT_FUNCTIONS`` names them; none of them, nor a
   function of its file it calls, refuses.
6. CLAIM CLEAR. An update under ``# access: claim clear (same row and field
   this request claimed)`` writes literal fields that the same file writes
   to that collection with a row check (the claim it undoes or settles).
6b. ROLLBACK OF THIS REQUEST'S OWN WRITE. A create or update under ``#
   access: rollback of this request's own write: <name>`` needs no row
   check. It is made in an ``except`` handler; its row (an update's id, a
   create's data) is made from <name>; and before that ``try`` its function
   wrote <name>: the data of a create/update of the same collection with a
   row check, or the result of such a write or of ``append_debit``.
7. (rule 3's delete clause, above).
8. NO SWALLOWING. A fence, require check or row check (directly, or through
   a function of the same file that makes one) inside a ``try`` whose broad
   handler (``Exception``, ``ValueError``, ``RuntimeError``, ...) comes
   before any handler of ``object_access.MUST_ESCAPE`` fails, unless that
   handler re-raises (a bare ``raise``, or ``if isinstance(exc,
   object_access.MUST_ESCAPE): raise`` after compensating).

``test_every_public_record_function_is_classified`` fails when somebody adds
a public function to ``object_records`` without saying whether it reads rows,
writes rows or does neither, so the list this guard polices cannot go stale.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import warnings
from pathlib import Path

import pytest

import object_records

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ROOT / "packages"

# Public object_records functions that return or change rows of a collection
# (or reveal whether a collection has any). Every one of them skips the
# permission engine.
READERS = frozenset({
    "list_collection_records",
    "read_collection_records",
    "read_collection_records_where",
    "read_collection_records_head",
    "read_collection_records_for_plan",
    "read_collection_records_and_candidates",
    "collection_records_payload",
    "get_collection_record",
    "list_append_collection_stats",
    "collection_has_records",
    # Replication readers (phase 3): whole-collection rows and hashes, for
    # the /replication/ routes only. A package object calling them must ask.
    "replication_snapshot",
    "replication_digest",
})
WRITERS = frozenset({
    "create_collection_record",
    "update_collection_record",
    "delete_collection_record",
    "compact_collection",
    "prune_collection_records",
    "append_collection_stats",
    # The replication journal's storage-level writers: a redo of a journal
    # entry and a package seed's copy (object_replication_journal).
    "journal_checkpoint",
    "journal_settle_tail",
    "write_seed_file_journalled",
    # A follower's storage-level writers (object_replication): the primary's
    # entries and snapshots, stored with no gate and no reaction.
    "apply_replicated_record",
    "apply_replicated_prune",
    "replace_replicated_collection",
})
# Public functions that neither read nor write a caller's rows: id and
# payload helpers, pure row filters, file locations, a lock-state probe, the
# names of collections.
NEUTRAL = frozenset({
    "compute_record_rev",
    "client_record_rev",
    "validate_record_id",
    "normalize_record_payload",
    "filter_records",
    "normalize_filter_value",
    "candidate_positions",
    "find_unique_violations",
    "collection_records_file",
    "iter_record_collections",
    "append_compact_min_rows",
    "in_locked_check",
    "recompute_computed_fields",
    "committed_prefix_len",
    # A records file's column names, from its header line: no row is read
    # (the configuration warnings ask which fields a collection holds).
    "stored_field_names",
})
RECORD_IO = READERS | WRITERS

# The Access methods that decide one collection, and where the collection
# sits among their positional arguments.
ASK = {"get": 0, "visible": 0, "reads_every_row": 0, "can": 1}

EXEMPT_RE = re.compile(r"#\s*access:\s*(?P<reason>\S.*?)\s*$")
# The collections a "box configuration" exemption may read without a fence
# (rule 3): the box's own settings, not a person's rows.
BOX_CONFIGURATION = frozenset({"app_settings", "feature_flags"})
# The Access methods that apply a caller's require rules to a collection,
# and where the collection sits among their positional arguments.
FENCE = {"fenced": 0, "fenced_row": 0, "within_requires": 1, "refuse_if_fenced": 0}
FENCED_WRITES = frozenset({"create_collection_record", "update_collection_record"})
MIN_REASON_WORDS = 2

# Rule 5: a read whose rows a gate sums or counts (a ceiling, a limit, an
# "already done" check, a capacity, a number allocation, a balance) carries
# this reason, reads every row, and refuses when the caller's require rules
# hide a relevant one (Access.refuse_if_fenced in the same function).
GATE_EVIDENCE = "gate evidence (unfenced; refuses if any row is fenced)"
# Rule 5b: a read whose rows only decide a yes/no about a SHARED resource
# (a promotion's use cap, a pickup window's places) for the caller: nothing
# of it is shown, copied or credited. It reads every row and never refuses:
# refusing would hand any "own rows" require a storefront-wide denial of
# service (third closing check, 2026-12-06). The guard checks it is not
# fenced, its function does not refuse on it, and its rows are not returned.
SHARED_COUNT = "shared count (unfenced; never refuses; none of its rows is returned)"
# Rule 6b: a compensating write that undoes this request's own earlier write
# (the void of a header it created, the reversal of a debit it made) needs no
# row check: a refusal would leave the forward write standing. It names the
# forward write's row: "# access: rollback of this request's own write: <name>".
ROLLBACK_OWN_RE = re.compile(r"^rollback of this request's own write:\s*(?P<name>[A-Za-z_]\w*)\s*$")
ROLLBACK_FORWARD = frozenset({"create_collection_record", "update_collection_record",
                              "append_debit"})
# Rule 6: a system write that undoes or settles the very row and field this
# request claimed (a claim marker, a spent approval) needs no row check of
# its own; the guard checks the claim it undoes.
CLAIM_CLEAR = "claim clear (same row and field this request claimed)"
# Rule 7: a delete that takes back a row this request created names the id
# it deletes: "# access: rollback: <id expression> was created by this request".
ROLLBACK_RE = re.compile(r"^rollback:\s*(?P<expr>.+?)\s+was created by this request\b")
# Exceptions an object must never swallow (object_access.MUST_ESCAPE): a
# handler that catches one of these broader classes must re-raise them.
SWALLOWING = frozenset({"Exception", "BaseException", "RuntimeError", "ValueError"})
ESCAPING = frozenset({"MUST_ESCAPE", "PolicyUnreadableError", "EvidenceFencedError",
                      "RowRefusedError"})
CHECKS = frozenset({"fenced", "fenced_row", "within_requires", "row_check", "refuse_if_fenced"})

HOW_TO_FIX = (
    "Ask the permission engine for this collection:\n"
    "    access = object_access.Access(request.get(\"_identity\"), base_dir=base)\n"
    "    record = access.get(\"<collection>\", record_id)   # None: missing OR refused\n"
    "    rows = access.visible(\"<collection>\", rows)       # what the API would list\n"
    "    if not access.can(\"update\", \"<collection>\", record): ...  # before a write\n"
    "or, if the call is legitimately outside a person's access, say why on the same\n"
    "line or the line above:\n"
    "    # access: <reason a reviewer can check against the code around it>\n"
    "(for example 'box configuration', 'system write after access check above',\n"
    "'admin-only object (execute grant role:admin)', 'public catalog'). "
    "See tests/test_object_access_guard.py and docs/permissions-model.md "
    "(\"The guard test\")."
)


def _object_files():
    files = sorted(PACKAGES.glob("*/objects/site/*.py"))
    files += sorted(PACKAGES.glob("*/objects/action/*.py"))
    return [path for path in files if path.name != "__init__.py"]


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _constants(tree: ast.Module) -> dict[str, str]:
    """Module-level NAME = "literal" assignments."""
    found: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            found[node.targets[0].id] = node.value.value
    return found


def _collection_key(node: ast.AST | None, constants: dict[str, str]) -> tuple[str, bool]:
    """(key, is_literal) for a collection argument."""
    if node is None:
        return "<no collection argument>", False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, True
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id], True
    return ast.unparse(node), False


class _Scan:
    """What one object file does with object_records and object_access."""

    def __init__(self, path: Path):
        self.path = path
        self.source = path.read_text(encoding="utf-8")
        self.lines = self.source.splitlines()
        with warnings.catch_warnings():
            # A shipped object with a regex in a plain string would warn here.
            warnings.simplefilter("ignore", SyntaxWarning)
            self.tree = ast.parse(self.source)
        self.constants = _constants(self.tree)
        self.module_names: set[str] = set()      # names bound to object_records
        self.function_names: dict[str, str] = {}  # local name -> record function
        self.access_module_names: set[str] = set()
        self.access_names: set[str] = set()       # names holding an Access
        self.asked: set[str] = set()              # collection keys asked of Access
        self.fenced: set[str] = set()             # collection keys fenced through Access
        self.sites: list[dict] = []
        self._imports()
        self._access_values()
        self._asked()
        self._sites()

    def _imports(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "object_records":
                        self.module_names.add(alias.asname or alias.name)
                    if alias.name == "object_access":
                        self.access_module_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module == "object_records":
                    for alias in node.names:
                        if alias.name in RECORD_IO:
                            self.function_names[alias.asname or alias.name] = alias.name
                if node.module == "object_access":
                    for alias in node.names:
                        if alias.name == "Access":
                            self.access_module_names.add("<from>")

    def _is_access_ctor(self, node: ast.AST | None) -> bool:
        return (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == "Access"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in self.access_module_names) or (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "Access" and "<from>" in self.access_module_names)

    def _access_values(self):
        """Names that hold an Access: assigned from one, or a parameter that
        is named ``access`` or annotated as one."""
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if self._is_access_ctor(value):
                    for target in targets:
                        if isinstance(target, ast.Name):
                            self.access_names.add(target.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                for arg in args.posonlyargs + args.args + args.kwonlyargs:
                    annotated = arg.annotation is not None and "Access" in ast.unparse(arg.annotation)
                    if annotated or arg.arg == "access":
                        self.access_names.add(arg.arg)

    def _is_access(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.access_names
        return self._is_access_ctor(node)

    def _asked(self):
        for node in ast.walk(self.tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "denied_by_rule" and node.args
                    # object_corrections.denied_by_rule(access, action, collection, row)
                    # keeps every deny and require rule: a fence for that collection.
                    and self._is_access(node.args[0]) and len(node.args) > 2):
                self.fenced.add(_collection_key(node.args[2], self.constants)[0])
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and self._is_access(node.func.value)):
                continue
            for methods, found in ((ASK, self.asked), (FENCE, self.fenced)):
                index = methods.get(node.func.attr)
                if index is not None and len(node.args) > index:
                    found.add(_collection_key(node.args[index], self.constants)[0])

    def _row_check_key(self, call: ast.Call | None) -> str | None:
        """The collection a write's ``row_check=access.row_check(action,
        collection)`` names, or None when the call passes none."""
        if call is None:
            return None
        for keyword in call.keywords:
            value = keyword.value
            if (keyword.arg == "row_check" and isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Attribute) and value.func.attr == "row_check"
                    and self._is_access(value.func.value) and len(value.args) > 1):
                return _collection_key(value.args[1], self.constants)[0]
        return None

    def _is_record_io(self, node: ast.AST) -> str | None:
        if (isinstance(node, ast.Attribute) and node.attr in RECORD_IO
                and isinstance(node.value, ast.Name) and node.value.id in self.module_names):
            return node.attr
        if isinstance(node, ast.Name) and node.id in self.function_names:
            return self.function_names[node.id]
        return None

    def _sites(self):
        parents: dict[int, ast.AST] = {}
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
        for node in sorted(ast.walk(self.tree), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))):
            function = self._is_record_io(node)
            if function is None:
                continue
            parent = parents.get(id(node))
            call = parent if isinstance(parent, ast.Call) and parent.func is node else None
            # A bare reference (passed around, aliased) is a use too: it has no
            # argument to resolve, so it can only be exempted or refused.
            first = None
            if call is not None:
                first = call.args[0] if call.args else next(
                    (kw.value for kw in call.keywords if kw.arg in ("collection", "name")), None)
            key, literal = _collection_key(first, self.constants) if call is not None else (
                "<referenced, not called>", False)
            statement = node
            while id(statement) in parents and not isinstance(statement, ast.stmt):
                statement = parents[id(statement)]
            top = getattr(statement, "lineno", node.lineno)
            end = max(node.lineno, getattr(first, "end_lineno", None) or node.lineno)
            enclosing = []
            walker = node
            while id(walker) in parents:
                walker = parents[id(walker)]
                if isinstance(walker, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    enclosing.append(walker)
            self.sites.append({
                "function": function, "line": node.lineno, "key": key, "literal": literal,
                "writes": function in WRITERS,
                "window": (top, node.lineno, end),
                "row_check": self._row_check_key(call),
                "call": call,
                # Innermost first; the last is the top-level function.
                "enclosing": enclosing,
                "wrapped_in": (parents.get(id(call)) if call is not None else None),
            })

    def exemption(self, site) -> str | None:
        top, line, end = site["window"]
        # The line above counts only when it is a comment line of its own: a
        # trailing comment on the previous statement belongs to that statement.
        above = self.lines[top - 2] if top >= 2 else ""
        candidates = ([above] if above.lstrip().startswith("#") else []) + [
            self.lines[number - 1] for number in range(top, end + 1)
            if 0 < number <= len(self.lines)]
        for text in candidates:
            match = EXEMPT_RE.search(text)
            if match:
                return match.group("reason")
        return None


# ---------------------------------------------------------------- manifests

def _manifest_objects() -> dict[str, str]:
    """repo-relative object path -> object id, from every package manifest."""
    found = {}
    for manifest in sorted(PACKAGES.glob("*/dbbasic-package.json")):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for entry in data.get("objects", []):
            found[_rel(manifest.parent / entry["path"])] = entry["id"]
    return found


def _all_rules() -> list[dict]:
    rules = []
    for rules_file in sorted(PACKAGES.glob("*/permissions/*.json")):
        data = json.loads(rules_file.read_text(encoding="utf-8"))
        rules.extend(rule for rule in data.get("rules", []) if isinstance(rule, dict))
    return rules


def _execute_grants(path: Path, objects: dict[str, str], rules: list[dict]):
    """(object id, the principals of every rule that lets someone execute it)."""
    object_id = objects.get(_rel(path))
    if object_id is None:
        return None, []
    return object_id, [
        str(rule.get("principal")) for rule in rules
        if rule.get("effect") == "allow" and rule.get("object_id") == object_id
        and "execute" in (rule.get("actions") or [])]


def _admin_only_problem(path: Path, objects: dict[str, str], rules: list[dict]) -> str | None:
    object_id, principals = _execute_grants(path, objects, rules)
    if object_id is None:
        return f"{_rel(path)} is not listed in its package manifest, so its grants cannot be read"
    others = sorted(set(principals) - {"role:admin"})
    if others:
        return f"{object_id} is also executable by {', '.join(others)}, so it is not admin-only"
    return None


def _role_only_problem(path: Path, objects: dict[str, str], rules: list[dict]) -> str | None:
    object_id, principals = _execute_grants(path, objects, rules)
    if object_id is None:
        return f"{_rel(path)} is not listed in its package manifest, so its grants cannot be read"
    if not principals:
        return f"no rule grants execute on {object_id}; name the role that may run it"
    open_to = sorted(p for p in set(principals) if not p.startswith("role:"))
    if open_to:
        return f"{object_id} is also executable by {', '.join(open_to)}, so it is not role-only"
    return None


def _public_read_problem(site, rules: list[dict]) -> str | None:
    if site["writes"]:
        return "'public' covers reads; a write needs its own reason"
    if not site["literal"]:
        return "the collection is not a literal here, so what is public cannot be checked"
    for rule in rules:
        if (rule.get("effect") == "allow" and rule.get("principal") == "public"
                and rule.get("collection") == site["key"] and "read" in (rule.get("actions") or [])):
            return None
    return f"no rule allows public to read {site['key']!r}"


def _unfenced_exemption(reason: str, site) -> bool:
    """Is this exemption on the short checked list that needs no fence?
    admin-only (checked against the grants: an admin passes every require),
    public (checked against the rules; reads only), and box configuration
    naming a configuration collection (BOX_CONFIGURATION), read only."""
    lowered = reason.lower()
    if lowered.startswith("admin-only"):
        return True
    if site["writes"]:
        return False
    if lowered.startswith("public"):
        return True
    return lowered.startswith("box configuration") and site["key"] in BOX_CONFIGURATION


def _access_calls(scan: _Scan, node: ast.AST, methods) -> list[ast.Call]:
    return [call for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr in methods and scan._is_access(call.func.value)]


def _gate_evidence_problem(site, scan: _Scan) -> str | None:
    """Rule 5: the marked read is not fenced, and its top-level function
    refuses when a relevant row is fenced from the caller."""
    if site["writes"]:
        return "gate evidence is a read; a write needs its own reason"
    wrapped = site["wrapped_in"]
    if (isinstance(wrapped, ast.Call) and isinstance(wrapped.func, ast.Attribute)
            and wrapped.func.attr in ("fenced", "fenced_row") and scan._is_access(wrapped.func.value)):
        return ("gate evidence must be read whole: a fenced read lets a require rule shrink "
                "what the gate sums (refuse with access.refuse_if_fenced instead)")
    if not site["enclosing"]:
        return "gate evidence must be read inside a function that refuses"
    top = site["enclosing"][-1]
    refusals = _access_calls(scan, top, {"refuse_if_fenced"})
    if not refusals:
        return (f"no access.refuse_if_fenced in {top.name}: a gate whose evidence a require rule "
                f"hides must refuse, not decide on part of it")
    if site["literal"]:
        keys = {_collection_key(call.args[0] if call.args else None, scan.constants)[0]
                for call in refusals}
        if site["key"] not in keys and not any(
                not _collection_key(call.args[0] if call.args else None, scan.constants)[1]
                for call in refusals):
            return f"{top.name} never refuses on {site['key']!r}"
    return None


def _names_outside_calls(node: ast.AST) -> set[str]:
    """Names a return expression hands back as they are: inside a literal, a
    comprehension or a subscript, but not as the argument of a call (a call
    makes something else of them, e.g. a count). Best effort."""
    found: set[str] = set()
    todo = [node]
    while todo:
        current = todo.pop()
        if isinstance(current, ast.Call):
            continue
        if isinstance(current, ast.Name):
            found.add(current.id)
        todo.extend(ast.iter_child_nodes(current))
    return found


def _shared_count_problem(site, scan: _Scan) -> str | None:
    """Rule 5b: a shared count reads every row (no fence), never refuses on
    the collection, and its rows do not flow into what its function returns."""
    if site["writes"]:
        return "a shared count is a read; a write needs its own reason"
    wrapped = site["wrapped_in"]
    if (isinstance(wrapped, ast.Call) and isinstance(wrapped.func, ast.Attribute)
            and wrapped.func.attr in ("fenced", "fenced_row") and scan._is_access(wrapped.func.value)):
        return ("a shared count is read whole: a fenced read lets a require rule shrink the "
                "count and hand a capped resource out twice")
    if not site["enclosing"]:
        return "a shared count must be read inside a function"
    top = site["enclosing"][-1]
    for call in _access_calls(scan, top, {"refuse_if_fenced"}):
        key, literal = _collection_key(call.args[0] if call.args else None, scan.constants)
        if not literal or key == site["key"]:
            return (f"{top.name} refuses on {site['key']!r}: a shared count never refuses (a "
                    f"refusal lets any 'own rows' require close the resource to everyone)")
    # Which names in the top-level function hold the read's rows: assigned
    # from an expression containing the read, or from a call to a nested
    # function that makes it.
    holders = {node.name for node in ast.walk(top)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not top
               and any(inner is site["call"] for inner in ast.walk(node))}
    tainted: set[str] = set()
    for node in ast.walk(top):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        carries = any(inner is site["call"] or (
            isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
            and inner.func.id in holders) for inner in ast.walk(node.value))
        if carries:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            tainted |= {name.id for target in targets for name in ast.walk(target)
                        if isinstance(name, ast.Name)}
    returns = [node for node in ast.walk(top) if isinstance(node, ast.Return)
               and node.value is not None
               and not any(node in ast.walk(inner) for inner in ast.walk(top)
                           if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                 ast.Lambda)) and inner is not top)]
    for node in returns:
        if any(inner is site["call"] for inner in ast.walk(node.value)):
            return f"{top.name} returns the rows of its shared count"
        leaked = _names_outside_calls(node.value) & tainted
        if leaked:
            return (f"{top.name} returns {sorted(leaked)} (line {node.lineno}), the rows of its "
                    f"shared count: only a yes/no or a count may leave it")
    return None


def _rollback_own_problem(site, scan: _Scan, name: str) -> str | None:
    """Rule 6b: a write that undoes this request's own earlier write, made in
    an ``except`` of its function, naming the forward write's row: the data
    a judged create/update of the same collection wrote, or the result of a
    forward write (append_debit) the rollback's own data is made from."""
    call = site["call"]
    if site["function"] not in FENCED_WRITES or call is None or len(call.args) < 2:
        return "a rollback of this request's own write is a create or update call"
    if not site["enclosing"]:
        return "a rollback must be inside the function that made the forward write"
    function = site["enclosing"][0]
    handler_try = next((node for node in ast.walk(function) if isinstance(node, ast.Try)
                        and any(call in ast.walk(handler) for handler in node.handlers)), None)
    if handler_try is None:
        return "a rollback undoes a write that failed after it: make it in an except handler"
    named_in = call.args[1] if site["function"] == "update_collection_record" else (
        call.args[1] if len(call.args) > 1 else None)
    if not any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(named_in)):
        what = "row id" if site["function"] == "update_collection_record" else "row"
        return f"the rollback's {what} is not made from {name!r}"
    for node in ast.walk(function):
        if getattr(node, "lineno", handler_try.lineno) >= handler_try.lineno:
            continue
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in FENCED_WRITES and len(node.args) > 1
                and isinstance(node.args[1], ast.Name) and node.args[1].id == name
                and _collection_key(node.args[0], scan.constants)[0] == site["key"]
                and scan._row_check_key(node) == site["key"]):
            return None
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr in ROLLBACK_FORWARD
                and (node.value.func.attr != "append_debit" or site["key"] == "wallet_entries")
                and (node.value.func.attr == "append_debit" or (
                    node.value.args and _collection_key(node.value.args[0], scan.constants)[0]
                    == site["key"] and scan._row_check_key(node.value) == site["key"]))
                and any(isinstance(target, ast.Name) and target.id == name
                        for target in node.targets)):
            return None
    return (f"no forward write of {name!r} before this try in {function.name}: a rollback "
            f"undoes a write this request made (a judged write of the same collection, or the "
            f"result of {sorted(ROLLBACK_FORWARD)})")


def _claim_clear_problem(site, scan: _Scan) -> str | None:
    """Rule 6: an update of a literal collection, with a literal set of
    fields, that this file also writes WITH a row check (the claim)."""
    call = site["call"]
    if site["function"] != "update_collection_record" or call is None or len(call.args) < 3:
        return "a claim clear is an update_collection_record(collection, id, {fields}) call"
    if not site["literal"]:
        return "a claim clear names its collection as a literal"
    changes = call.args[2]
    if not (isinstance(changes, ast.Dict) and all(
            isinstance(key, ast.Constant) for key in changes.keys)):
        return "a claim clear writes a literal set of fields"
    fields = {key.value for key in changes.keys}
    for other in scan.sites:
        if (other is site or other["key"] != site["key"] or other["row_check"] != site["key"]
                or other["function"] not in FENCED_WRITES or other["call"] is None):
            continue
        data = other["call"].args[2] if other["function"] == "update_collection_record" \
            and len(other["call"].args) > 2 else (other["call"].args[1]
                                                  if len(other["call"].args) > 1 else None)
        if fields <= _literal_keys(data, other):
            return None
    return (f"no write of {sorted(fields)} on {site['key']!r} with a row check in this file: "
            f"a claim clear undoes a claim this request made")


def _literal_keys(data, site) -> set[str]:
    """The constant keys a write's data argument certainly carries: a dict
    literal's, or those of the dict literal its name was assigned in the
    same function."""
    if isinstance(data, ast.Dict):
        return {key.value for key in data.keys if isinstance(key, ast.Constant)}
    if isinstance(data, ast.Name) and site["enclosing"]:
        found: set[str] = set()
        for node in ast.walk(site["enclosing"][0]):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == data.id for t in node.targets)):
                found |= {key.value for key in node.value.keys if isinstance(key, ast.Constant)}
        return found
    return set()


def _delete_problem(site, scan: _Scan, exempt_reason: str) -> str | None:
    """Rule 7: an exempted delete is asked about for delete in its own
    function, or is a checked rollback of a create made in this file."""
    for function in site["enclosing"]:
        for call in _access_calls(scan, function, {"refuse_if_fenced", "within_requires", "can"}):
            position = 0 if call.func.attr == "refuse_if_fenced" else 1
            action = (call.args[2] if call.func.attr == "refuse_if_fenced" and len(call.args) > 2
                      else call.args[0] if call.func.attr != "refuse_if_fenced" and call.args
                      else None)
            if (len(call.args) > position
                    and _collection_key(call.args[position], scan.constants)[0] == site["key"]
                    and isinstance(action, ast.Constant) and action.value == "delete"):
                return None
    match = ROLLBACK_RE.match(exempt_reason)
    call = site["call"]
    if match and call is not None and len(call.args) > 1:
        if ast.unparse(call.args[1]) != match.group("expr").strip():
            return (f"the rollback names {match.group('expr')!r} but deletes "
                    f"{ast.unparse(call.args[1])!r}")
        if any(other["function"] == "create_collection_record" and other["row_check"] == site["key"]
               for other in scan.sites):
            return None
        return f"no create of {site['key']!r} with a row check in this file to roll back"
    return (f"ask access.refuse_if_fenced({site['key']}, rows, 'delete') (or within_requires"
            f"('delete', ...)) in this function before the delete, or, for a row this request "
            f"created, say '# access: rollback: <id> was created by this request'")


def _fence_problem(site, scan: _Scan, *, exempt_reason: str | None) -> str | None:
    """Rules 3 to 7: None when the caller's require rules are applied to
    this site's collection, otherwise what is missing."""
    if exempt_reason is not None and _unfenced_exemption(exempt_reason, site):
        return None
    if exempt_reason is not None and exempt_reason.startswith(GATE_EVIDENCE):
        return _gate_evidence_problem(site, scan)
    if exempt_reason is not None and exempt_reason.startswith(SHARED_COUNT):
        return _shared_count_problem(site, scan)
    if exempt_reason is not None and ROLLBACK_OWN_RE.match(exempt_reason):
        return _rollback_own_problem(site, scan, ROLLBACK_OWN_RE.match(exempt_reason).group("name"))
    if exempt_reason is not None and exempt_reason.startswith(CLAIM_CLEAR):
        if site["function"] == "get_collection_record":
            return None   # the claim's own row, read to clear it; nothing of it is used
        return _claim_clear_problem(site, scan)
    if site["function"] in FENCED_WRITES:
        if site["row_check"] == site["key"]:
            return None
        return (f"pass row_check=access.row_check(<action>, {site['key']}) on this write, so a "
                "require rule is judged on the row as stored")
    if exempt_reason is None:
        return None  # rule 1's ask decides a read or a delete, require included
    if site["function"] == "delete_collection_record":
        return _delete_problem(site, scan, exempt_reason)
    if site["key"] in scan.fenced or site["key"] in scan.asked:
        return None
    if site["writes"]:
        return (f"'{exempt_reason}' does not apply the caller's require rules: ask "
                f"access.within_requires(<action>, {site['key']}, row) before this write")
    return (f"'{exempt_reason}' does not apply the caller's require rules: pass the rows "
            f"through access.fenced({site['key']}, rows) (or ask access.within_requires, or "
            f"decide it through Access) in this file")


def _check_reason(reason: str, site, scan: _Scan, objects, rules) -> str | None:
    """None when the exemption stands, otherwise why it does not."""
    lowered = reason.lower()
    if lowered.startswith("admin-only"):
        return _admin_only_problem(scan.path, objects, rules)
    if lowered.startswith("role-only"):
        return _role_only_problem(scan.path, objects, rules)
    if lowered.startswith("public"):
        return _public_read_problem(site, rules)
    if len(reason.split()) < MIN_REASON_WORDS:
        return "give a reason a reviewer can check, in at least two words"
    return None


# -------------------------------------------------------------------- tests

def _violations() -> list[str]:
    objects = _manifest_objects()
    rules = _all_rules()
    problems = []
    for path in _object_files():
        scan = _Scan(path)
        for site in scan.sites:
            reason = scan.exemption(site)
            where = f"{_rel(path)}:{site['line']}"
            what = f"object_records.{site['function']}({site['key']})"
            fence = _fence_problem(site, scan, exempt_reason=reason)
            if fence:
                problems.append(f"{where}  {what}\n    {fence}")
            if reason is not None:
                bad = _check_reason(reason, site, scan, objects, rules)
                if bad:
                    problems.append(f"{where}  {what}\n    '# access: {reason}' does not hold: {bad}")
                continue
            if site["literal"] and site["key"] in scan.asked:
                continue
            if not site["literal"] and site["key"] in scan.asked:
                continue
            if scan.asked:
                asked = ", ".join(sorted(repr(key) for key in scan.asked))
                detail = (f"this file asks object_access about {asked} but not about "
                          f"{site['key']!r}")
            else:
                detail = "this file never asks object_access"
            problems.append(f"{where}  {what}\n    {detail}")
    return problems


def _caught(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"<bare>"}
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {kind.attr if isinstance(kind, ast.Attribute) else getattr(kind, "id", "")
            for kind in kinds}


def _reraises(handler: ast.ExceptHandler) -> bool:
    """Does the handler hand MUST_ESCAPE on: a bare ``raise`` at its top
    level, or ``if isinstance(exc, ...MUST_ESCAPE): raise``."""
    for statement in handler.body:
        if isinstance(statement, ast.Raise) and (
                statement.exc is None or (isinstance(statement.exc, ast.Name)
                                          and statement.exc.id == handler.name)):
            return True
        if (isinstance(statement, ast.If) and isinstance(statement.test, ast.Call)
                and isinstance(statement.test.func, ast.Name)
                and statement.test.func.id == "isinstance" and len(statement.test.args) == 2
                and "MUST_ESCAPE" in ast.unparse(statement.test.args[1])
                and any(isinstance(inner, ast.Raise) for inner in statement.body)):
            return True
    return False


def _swallow_problems(scan: _Scan) -> list[tuple[int, str]]:
    """Rule 8: a fence, require check or row check whose refusal a broad
    ``except`` would turn into an ordinary answer. Calls to functions of the
    same file that make such a check count as the check (to a fixpoint)."""
    functions = {node.name: node for node in ast.walk(scan.tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    checking = {name for name, node in functions.items() if _access_calls(scan, node, CHECKS)}
    while True:
        more = {name for name, node in functions.items() if name not in checking and any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id in checking for call in ast.walk(node))}
        if not more:
            break
        checking |= more
    found = []
    for node in ast.walk(scan.tree):
        if not isinstance(node, ast.Try):
            continue
        for handler in node.handlers:
            caught = _caught(handler)
            if caught & ESCAPING:
                break     # an earlier handler hands the refusals on
            if not caught & (SWALLOWING | {"<bare>"}):
                continue
            if _reraises(handler):
                break
            for statement in node.body:
                for call in ast.walk(statement):
                    if not isinstance(call, ast.Call):
                        continue
                    direct = (isinstance(call.func, ast.Attribute) and call.func.attr in CHECKS
                              and scan._is_access(call.func.value))
                    local = isinstance(call.func, ast.Name) and call.func.id in checking
                    if direct or local:
                        found.append((call.lineno, ast.unparse(call.func)))
            break
    return sorted(set(found))


def test_no_object_swallows_a_refusal_or_an_unreadable_policy():
    """PolicyUnreadableError, EvidenceFencedError and RowRefusedError
    (object_access.MUST_ESCAPE) reach the server, which answers 503 or 403
    with nothing written. A broad ``except`` around a check turned them into
    "not found", "shop not installed" or a silent pass (counter_correct's
    approval give-back)."""
    problems = [f"{_rel(path)}:{line}  {what}(...) inside a broad except that does not "
                f"re-raise object_access.MUST_ESCAPE"
                for path in _object_files() for line, what in _swallow_problems(_Scan(path))]
    assert not problems, (
        "\n".join(problems) + "\n\nAdd `except object_access.MUST_ESCAPE: raise` before the "
        "broad handler (or re-raise them from it after any compensation).")


# Functions that sum or count gate evidence (HIGH-1 of the second closing
# check, 2026-12-06): none of them, nor anything of this file they call, may
# fence a read, and each must refuse when a relevant row is fenced.
GATE_FUNCTIONS = {
    "packages/app-disputes/objects/action/resolve_dispute.py": (
        "_credit_ceiling", "_already_refunded", "_already_replaced", "_already_credited",
        "_dispute_currency"),
    "packages/app-shipping/objects/action/create_shipment.py": ("_remaining_by_line",),
    "packages/app-shop/objects/action/checkout.py": ("_count_the_slot",
                                                     "_record_notify_interest"),
    "packages/app-counter/objects/action/counter_correct.py": ("_evidence",),
    "packages/app-counter/objects/action/counter_void.py": ("_evidence",),
    "packages/app-counter/objects/action/counter_remake.py": ("_moved_for",),
    "packages/app-receiving/objects/action/receive_goods.py": ("_outstanding_by_line",),
    "packages/app-returns/objects/action/authorize_return.py": ("_returnable_by_line",),
    "packages/app-orders/objects/action/dropship_order.py": ("_moves_against",),
    "packages/app-payments/objects/action/stripe_checkout.py": ("_open_balance_cents",),
    "packages/app-banking/objects/action/record_count.py": ("_book_state",),
    "packages/app-invoices/objects/action/generate_tm_invoice.py": ("_claim_number",),
    "packages/app-runner/objects/action/run_template.py": ("_wallet_for",),
}

# Functions whose only answer about their evidence is a yes/no on a SHARED
# resource (rule 5b; decided in the third closing check, 2026-12-06): each
# makes a shared-count read, and neither it nor a function of its file it
# calls refuses on fenced rows.
SHARED_COUNT_FUNCTIONS = {
    "packages/app-promotions/objects/action/check_promotion.py": ("POST",),
    "packages/app-shop/objects/action/checkout.py": ("_promotion_gate", "_lapsed_holds"),
    "packages/app-pickup/objects/action/pickup_slots.py": ("_lapsed_holds",),
}


def _gate_function_problems(path: Path, names) -> list[str]:
    scan = _Scan(path)
    functions = {node.name: node for node in ast.walk(scan.tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    problems = []
    for name in names:
        if name not in functions:
            problems.append(f"{_rel(path)}: no function {name}")
            continue
        reach, todo = set(), [name]
        while todo:
            current = todo.pop()
            if current in reach or current not in functions:
                continue
            reach.add(current)
            todo += [call.func.id for call in ast.walk(functions[current])
                     if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)]
        fenced = [call for current in sorted(reach)
                  for call in _access_calls(scan, functions[current], {"fenced", "fenced_row"})]
        if fenced:
            problems.append(f"{_rel(path)}:{fenced[0].lineno} {name} fences its evidence")
        if not any(_access_calls(scan, functions[current], {"refuse_if_fenced"})
                   for current in reach):
            problems.append(f"{_rel(path)}: {name} never refuses on fenced evidence")
    return problems


def test_gates_read_their_evidence_whole_and_refuse_when_it_is_fenced():
    problems = [problem for rel, names in GATE_FUNCTIONS.items()
                for problem in _gate_function_problems(ROOT / rel, names)]
    assert not problems, "\n".join(problems)


def _shared_count_function_problems(path: Path, names) -> list[str]:
    scan = _Scan(path)
    functions = {node.name: node for node in ast.walk(scan.tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    problems = []
    for name in names:
        if name not in functions:
            problems.append(f"{_rel(path)}: no function {name}")
            continue
        reach, todo = set(), [name]
        while todo:
            current = todo.pop()
            if current in reach or current not in functions:
                continue
            reach.add(current)
            todo += [call.func.id for call in ast.walk(functions[current])
                     if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)]
        refusing = [call for current in sorted(reach)
                    for call in _access_calls(scan, functions[current], {"refuse_if_fenced"})]
        if refusing:
            problems.append(f"{_rel(path)}:{refusing[0].lineno} {name} refuses on fenced rows: "
                            f"a shared count never refuses")
        marked = [site for site in scan.sites if functions[name] in site["enclosing"]
                  and (scan.exemption(site) or "").startswith(SHARED_COUNT)]
        if not marked:
            problems.append(f"{_rel(path)}: {name} makes no shared-count read")
    return problems


def test_shared_counts_read_whole_and_never_refuse():
    problems = [problem for rel, names in SHARED_COUNT_FUNCTIONS.items()
                for problem in _shared_count_function_problems(ROOT / rel, names)]
    assert not problems, "\n".join(problems)


def test_objects_that_touch_records_decide_access_or_say_why():
    problems = _violations()
    assert not problems, (
        f"{len(problems)} direct record call(s) in a page or action neither ask the "
        f"permission engine nor say why they need not:\n\n"
        + "\n".join(problems) + "\n\n" + HOW_TO_FIX)


def test_every_public_record_function_is_classified():
    public = {
        name for name, value in vars(object_records).items()
        if inspect.isfunction(value) and not name.startswith("_")
        and value.__module__ == object_records.__name__
    }
    unclassified = sorted(public - RECORD_IO - NEUTRAL)
    assert not unclassified, (
        "object_records gained public function(s) the access guard has not classified: "
        f"{unclassified}. Add each to READERS or WRITERS (it reads or changes a "
        "collection's rows) or to NEUTRAL (it does neither) in tests/test_object_access_guard.py.")
    stale = sorted((RECORD_IO | NEUTRAL) - public)
    assert not stale, f"the guard names object_records functions that no longer exist: {stale}"


# The guard itself, on code that is wrong and code that is right.

def _scan_source(tmp_path, source: str, name="probe.py"):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return _Scan(path)


def _unexplained(scan: _Scan) -> list[dict]:
    return [s for s in scan.sites
            if scan.exemption(s) is None and not (s["key"] in scan.asked)]


def test_the_guard_flags_a_read_with_no_access_question(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base):\n"
        "    return object_records.get_collection_record('orders', 'o1', base_dir=base)\n"))
    assert [s["key"] for s in _unexplained(scan)] == ["orders"]


def test_the_guard_flags_every_spelling_of_the_import(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records as r\n"
        "from object_records import update_collection_record as put\n"
        "def run(base):\n"
        "    r.read_collection_records('orders', base_dir=base)\n"
        "    put('orders', 'o1', {}, base_dir=base)\n"
        "    fn = r.delete_collection_record\n"))
    assert [s["function"] for s in scan.sites] == [
        "read_collection_records", "update_collection_record", "delete_collection_record"]
    assert len(_unexplained(scan)) == 3


def test_asking_about_one_collection_does_not_cover_another(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "def run(request, base):\n"
        "    access = object_access.Access(request.get('_identity'), base_dir=base)\n"
        "    order = access.get('orders', 'o1')\n"
        "    object_records.get_collection_record('orders', 'o1', base_dir=base)\n"
        "    object_records.read_collection_records('order_lines', base_dir=base)\n"))
    assert [s["key"] for s in _unexplained(scan)] == ["order_lines"]


def test_a_dict_get_is_not_an_access_question(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "def run(row, base):\n"
        "    row.get('orders')\n"
        "    object_records.read_collection_records('orders', base_dir=base)\n"))
    assert [s["key"] for s in _unexplained(scan)] == ["orders"]


def test_constants_and_each_ask_method_are_resolved(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "RUNS = 'template_runs'\n"
        "def run(request, base, access):\n"
        "    mine = object_access.Access(None, base_dir=base)\n"
        "    mine.can('update', RUNS, {})\n"
        "    access.visible('wallets', [])\n"
        "    access.reads_every_row(collection)\n"
        "    object_records.update_collection_record(RUNS, 'r1', {}, base_dir=base)\n"
        "    object_records.read_collection_records('wallets', base_dir=base)\n"
        "    object_records.read_collection_records(collection, base_dir=base)\n"))
    assert _unexplained(scan) == []


def test_an_exemption_comment_covers_its_own_line_or_the_line_above(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base):\n"
        "    # access: box configuration\n"
        "    a = object_records.read_collection_records('app_settings', base_dir=base)\n"
        "    b = object_records.read_collection_records('app_settings', base_dir=base)  # access: box configuration\n"
        "    c = object_records.read_collection_records('app_settings', base_dir=base)\n"
        "    d = object_records.read_collection_records(\n"
        "        'app_settings',  # access: box configuration\n"
        "        base_dir=base)\n"))
    assert [s["line"] for s in _unexplained(scan)] == [6]


def test_an_exemption_must_give_a_reason(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base):\n"
        "    object_records.read_collection_records('x', base_dir=base)  # access: ok\n"))
    [site] = scan.sites
    reason = scan.exemption(site)
    assert _check_reason(reason, site, scan, {}, []) is not None
    assert _check_reason("system write after access check above", site, scan, {}, []) is None


def test_admin_only_and_public_reasons_are_checked_against_the_rules(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base):\n"
        "    object_records.read_collection_records('products', base_dir=base)\n"
        "    object_records.update_collection_record('products', 'p', {}, base_dir=base)\n"))
    read, write = scan.sites
    rules = [
        {"effect": "allow", "principal": "public", "actions": ["read"], "collection": "products"},
        {"effect": "allow", "principal": "role:admin", "actions": ["execute"], "object_id": "site_probe"},
    ]
    assert _check_reason("public catalog", read, scan, {}, rules) is None
    assert _check_reason("public catalog", read, scan, {}, []) is not None
    assert _check_reason("public catalog", write, scan, {}, rules) is not None
    scan.path = ROOT / "probe.py"
    objects = {_rel(scan.path): "site_probe"}
    admin_only = "admin-only object (execute grant role:admin)"
    assert _check_reason(admin_only, read, scan, objects, rules) is None
    assert _check_reason(admin_only, read, scan, objects, rules[:1]) is None   # no grant: admin only
    # A role-only claim needs a grant, and only role grants.
    assert _check_reason("role-only object (role:manager)", read, scan, objects, rules[:1]) is not None
    manager = {"effect": "allow", "principal": "role:manager", "actions": ["execute"],
               "object_id": "site_probe"}
    assert _check_reason("role-only object (role:manager)", read, scan, objects, rules + [manager]) is None
    rules.append({"effect": "allow", "principal": "registered", "actions": ["execute"],
                  "object_id": "site_probe"})
    assert _check_reason(admin_only, read, scan, objects, rules) is not None
    assert _check_reason("role-only object (role:manager)", read, scan, objects, rules + [manager]) is not None
    assert _check_reason("admin-only object", read, scan, {}, rules) is not None   # not in a manifest


def test_the_failure_message_says_what_to_do():
    assert "object_access.Access" in HOW_TO_FIX and "# access: <reason" in HOW_TO_FIX


# Rules 3 and 4: require rules on exemptions that claim the caller's rows or
# a role, and on writes decided through Access.

def _fence_problems(scan: _Scan) -> list[tuple[int, str]]:
    return [(site["line"], site["key"]) for site in scan.sites
            if _fence_problem(site, scan, exempt_reason=scan.exemption(site))]


def test_an_own_rows_read_must_pass_through_the_callers_fence(tmp_path):
    unfenced = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, user):\n"
        "    # access: own rows only: kept to owner_id == the caller's user_id here\n"
        "    return [r for r in object_records.read_collection_records('wallets', base_dir=base)\n"
        "            if r.get('owner_id') == user]\n"))
    assert _fence_problems(unfenced) == [(4, "wallets")]
    fenced = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "def run(base, user, access):\n"
        "    # access: own rows only: kept to owner_id == the caller's user_id here\n"
        "    rows = object_records.read_collection_records('wallets', base_dir=base)\n"
        "    return access.fenced('wallets', rows)\n"), name="fenced.py")
    assert _fence_problems(fenced) == []


def test_a_role_only_write_must_pass_a_row_check_for_its_own_collection(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, access):\n"
        "    # access: role-only object (execute grant role:manager)\n"
        "    object_records.create_collection_record('invoices', {}, base_dir=base)\n"
        "    # access: role-only object (execute grant role:manager)\n"
        "    object_records.create_collection_record('invoices', {}, base_dir=base,\n"
        "        row_check=access.row_check('create', 'invoice_lines'))\n"
        "    # access: role-only object (execute grant role:manager)\n"
        "    object_records.create_collection_record('invoices', {}, base_dir=base,\n"
        "        row_check=access.row_check('create', 'invoices'))\n"))
    assert _fence_problems(scan) == [(4, "invoices"), (6, "invoices")]


def test_a_write_decided_through_access_must_still_check_the_row_after_it(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "def run(base, access, scan):\n"
        "    if not access.can('update', 'scans', scan):\n"
        "        return\n"
        "    object_records.update_collection_record('scans', 's', {}, base_dir=base)\n"
        "    object_records.update_collection_record('scans', 's', {}, base_dir=base,\n"
        "        row_check=access.row_check('update', 'scans'))\n"
        "    object_records.delete_collection_record('scans', 's', base_dir=base)\n"))
    assert _fence_problems(scan) == [(5, "scans")]


def test_other_exemptions_and_denied_by_rule_are_read_as_written(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_corrections, object_records\n"
        "def run(base, access):\n"
        "    # access: box configuration\n"
        "    object_records.read_collection_records('app_settings', base_dir=base)\n"
        "    # access: role-only object (execute grant role:clerk)\n"
        "    row = object_records.get_collection_record('shipments', 's', base_dir=base)\n"
        "    object_corrections.denied_by_rule(access, 'read', 'shipments', row)\n"))
    assert _fence_problems(scan) == []


def test_any_exempted_write_but_an_admin_only_one_must_pass_a_row_check(tmp_path):
    """Whatever the reason says: a write a person's request makes is judged
    on the row as stored. Only admin-only needs none (an admin passes every
    require)."""
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, access):\n"
        "    # access: system write after access check above (the order read through Access)\n"
        "    object_records.update_collection_record('orders', 'o', {}, base_dir=base)\n"
        "    # access: guest checkout: the basket is found by its session token\n"
        "    object_records.create_collection_record('carts', {}, base_dir=base)\n"
        "    # access: box configuration, an unset key written by the account setup\n"
        "    object_records.create_collection_record('app_settings', {}, base_dir=base)\n"
        "    # access: admin-only object (execute grant role:admin)\n"
        "    object_records.create_collection_record('app_settings', {}, base_dir=base)\n"
        "    # access: system write after access check above (the order read through Access)\n"
        "    object_records.update_collection_record('orders', 'o', {}, base_dir=base,\n"
        "        row_check=access.row_check('update', 'orders'))\n"))
    assert _fence_problems(scan) == [(4, "orders"), (6, "carts"), (8, "app_settings")]


def test_any_exempted_read_off_the_short_list_must_be_fenced_or_asked(tmp_path):
    """The short list: admin-only, public (checked against the rules) and
    box configuration of app_settings or feature_flags. Anything else, a
    capability link, the children of a record read through Access, a guest
    basket, needs the caller's require rules applied in the file."""
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, access):\n"
        "    # access: lines of the order read through Access above\n"
        "    object_records.read_collection_records('order_lines', base_dir=base)\n"
        "    # access: capability link: the invoice is found by its secret portal token\n"
        "    object_records.get_collection_record('invoices', 'i', base_dir=base)\n"
        "    # access: box configuration\n"
        "    object_records.read_collection_records('products', base_dir=base)\n"
        "    # access: box configuration\n"
        "    object_records.read_collection_records('feature_flags', base_dir=base)\n"
        "    # access: admin-only object (execute grant role:admin)\n"
        "    object_records.read_collection_records('orders', base_dir=base)\n"
        "    # access: public catalog\n"
        "    object_records.read_collection_records('products', base_dir=base)\n"))
    assert _fence_problems(scan) == [(4, "order_lines"), (6, "invoices"), (8, "products")]
    fenced = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, access):\n"
        "    # access: lines of the order read through Access above\n"
        "    access.fenced('order_lines', object_records.read_collection_records('order_lines', base_dir=base))\n"
        "    # access: capability link: the invoice is found by its secret portal token\n"
        "    access.fenced_row('invoices', object_records.get_collection_record('invoices', 'i', base_dir=base))\n"),
        name="fenced.py")
    assert _fence_problems(fenced) == []


def test_a_delete_passes_only_as_a_named_rollback_or_after_a_delete_ask(tmp_path):
    """A create of the same collection in the file no longer covers every
    delete of it (cart.py's ``clear`` passed that way by accident): the
    delete names the id this request created, or its function asks the
    caller's require rules about deleting those rows."""
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def run(base, access, order_id, item, items):\n"
        "    # access: guest checkout: the order is created for the basket\n"
        "    object_records.create_collection_record('orders', {'id': order_id}, base_dir=base,\n"
        "        row_check=access.row_check('create', 'orders'))\n"
        "    # access: guest checkout: undoing the order above\n"
        "    object_records.delete_collection_record('orders', order_id, base_dir=base)\n"
        "    # access: rollback: order_id was created by this request\n"
        "    object_records.delete_collection_record('orders', order_id, base_dir=base)\n"
        "    # access: rollback: other_id was created by this request\n"
        "    object_records.delete_collection_record('orders', order_id, base_dir=base)\n"
        "    # access: rollback: c was created by this request\n"
        "    object_records.delete_collection_record('carts', c, base_dir=base)\n"
        "    # access: guest basket: its own lines\n"
        "    object_records.delete_collection_record('cart_items', item, base_dir=base)\n"
        "def clear(base, access, items):\n"
        "    access.refuse_if_fenced('cart_items', items, 'delete')\n"
        "    for item in items:\n"
        "        # access: guest basket: its own lines\n"
        "        object_records.delete_collection_record('cart_items', item, base_dir=base)\n"
        "def read_only_fence(base, access, items):\n"
        "    access.refuse_if_fenced('cart_items', items)\n"
        "    # access: guest basket: its own lines\n"
        "    object_records.delete_collection_record('cart_items', 'x', base_dir=base)\n"))
    assert _fence_problems(scan) == [(7, "orders"), (11, "orders"), (13, "carts"),
                                     (15, "cart_items"), (24, "cart_items")]


def test_gate_evidence_is_read_whole_and_its_function_refuses(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def ceiling(base, access):\n"
        "    # access: gate evidence (unfenced; refuses if any row is fenced)\n"
        "    rows = object_records.read_collection_records('wallet_entries', base_dir=base)\n"
        "    access.refuse_if_fenced('wallet_entries', rows)\n"
        "    return sum(1 for _ in rows)\n"
        "def fenced_gate(base, access):\n"
        "    # access: gate evidence (unfenced; refuses if any row is fenced)\n"
        "    rows = access.fenced('refunds', object_records.read_collection_records('refunds', base_dir=base))\n"
        "    access.refuse_if_fenced('refunds', rows)\n"
        "def no_refusal(base, access):\n"
        "    # access: gate evidence (unfenced; refuses if any row is fenced)\n"
        "    return object_records.read_collection_records('payments', base_dir=base)\n"
        "def other_collection(base, access):\n"
        "    # access: gate evidence (unfenced; refuses if any row is fenced)\n"
        "    rows = object_records.read_collection_records('orders', base_dir=base)\n"
        "    access.refuse_if_fenced('invoices', rows)\n"))
    assert _fence_problems(scan) == [(9, "refunds"), (13, "payments"), (16, "orders")]


def test_a_shared_count_is_read_whole_never_refuses_and_is_not_returned(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def capped(base, access, promo):\n"
        "    # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "    used = object_records.read_collection_records('promotion_redemptions', base_dir=base)\n"
        "    return {'ok': len(used) < 3}\n"
        "def nested(base, access):\n"
        "    def rows(c):\n"
        "        # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "        return object_records.read_collection_records(c, base_dir=base)\n"
        "    orders = rows('orders')\n"
        "    return count(orders)\n"
        "def fenced(base, access):\n"
        "    # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "    return len(access.fenced('orders', object_records.read_collection_records('orders', base_dir=base)))\n"
        "def refusing(base, access):\n"
        "    # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "    used = object_records.read_collection_records('payments', base_dir=base)\n"
        "    access.refuse_if_fenced('payments', used)\n"
        "    return len(used)\n"
        "def leaking(base, access):\n"
        "    # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "    used = object_records.read_collection_records('invoices', base_dir=base)\n"
        "    return {'ok': True, 'used': [row['id'] for row in used]}\n"
        "def leaking_through_a_helper(base, access):\n"
        "    def rows(c):\n"
        "        # access: shared count (unfenced; never refuses; none of its rows is returned)\n"
        "        return object_records.read_collection_records(c, base_dir=base)\n"
        "    held = rows('pickup_slots')\n"
        "    return held\n"))
    assert _fence_problems(scan) == [(14, "orders"), (17, "payments"), (22, "invoices"),
                                     (27, "c")]


def test_a_rollback_of_this_requests_own_write_names_the_row_it_undoes(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records, object_wallet\n"
        "def credit_note(base, access, header, line):\n"
        "    # access: system write after access check above (the bill read through Access)\n"
        "    object_records.create_collection_record('invoices', header, base_dir=base,\n"
        "        row_check=access.row_check('create', 'invoices'))\n"
        "    try:\n"
        "        add(line)\n"
        "    except Exception:\n"
        "        # access: rollback of this request's own write: header\n"
        "        object_records.update_collection_record('invoices', header['id'], {'status': 'void'}, base_dir=base)\n"
        "        # access: rollback of this request's own write: other\n"
        "        object_records.update_collection_record('invoices', other['id'], {'status': 'void'}, base_dir=base)\n"
        "        # access: rollback of this request's own write: header\n"
        "        object_records.update_collection_record('orders', header['id'], {'status': 'void'}, base_dir=base)\n"
        "        raise\n"
        "    # access: rollback of this request's own write: header\n"
        "    object_records.update_collection_record('invoices', header['id'], {'status': 'void'}, base_dir=base)\n"
        "def spend(base, access, wallet_id):\n"
        "    stored = object_wallet.append_debit(wallet_id, None, base_dir=base)\n"
        "    try:\n"
        "        pay()\n"
        "    except Exception:\n"
        "        # access: rollback of this request's own write: stored\n"
        "        object_records.create_collection_record('wallet_entries', {'amount_minor': -stored['amount_minor']}, base_dir=base)\n"
        "        # access: rollback of this request's own write: stored\n"
        "        object_records.create_collection_record('payments', {'amount_minor': -stored['amount_minor']}, base_dir=base)\n"))
    assert _fence_problems(scan) == [(12, "invoices"), (14, "orders"), (17, "invoices"),
                                     (26, "payments")]


def test_a_claim_clear_must_undo_a_claim_this_file_writes_with_a_row_check(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_records\n"
        "def claim(base, access, d):\n"
        "    # access: system write after access check above (the dispute read through Access)\n"
        "    object_records.update_collection_record('disputes', d, {'resolution_claim': 'x'},\n"
        "        base_dir=base, row_check=access.row_check('update', 'disputes'))\n"
        "def release(base, d):\n"
        "    # access: claim clear (same row and field this request claimed)\n"
        "    object_records.update_collection_record('disputes', d, {'resolution_claim': ''},\n"
        "        base_dir=base)\n"
        "    # access: claim clear (same row and field this request claimed)\n"
        "    object_records.update_collection_record('disputes', d, {'status': 'open'},\n"
        "        base_dir=base)\n"
        "    # access: claim clear (same row and field this request claimed)\n"
        "    object_records.update_collection_record('orders', d, {'resolution_claim': ''},\n"
        "        base_dir=base)\n"))
    assert _fence_problems(scan) == [(11, "disputes"), (14, "orders")]


def test_the_guard_flags_a_check_inside_a_broad_except_that_swallows(tmp_path):
    scan = _scan_source(tmp_path, (
        "import object_access, object_records\n"
        "def helper(access, rows):\n"
        "    return access.fenced('carts', rows)\n"
        "def swallowed(base, access, rows):\n"
        "    try:\n"
        "        return access.fenced('carts', rows)\n"
        "    except Exception:\n"
        "        return []\n"
        "def swallowed_through_a_helper(base, access, rows):\n"
        "    try:\n"
        "        return helper(access, rows)\n"
        "    except (LookupError, ValueError):\n"
        "        return []\n"
        "def handed_on(base, access, rows):\n"
        "    try:\n"
        "        return access.fenced('carts', rows)\n"
        "    except object_access.MUST_ESCAPE:\n"
        "        raise\n"
        "    except Exception:\n"
        "        return []\n"
        "def compensated(base, access, d):\n"
        "    try:\n"
        "        object_records.update_collection_record('x', d, {}, base_dir=base,\n"
        "            row_check=access.row_check('update', 'x'))\n"
        "    except Exception as exc:\n"
        "        undo()\n"
        "        if isinstance(exc, object_access.MUST_ESCAPE):\n"
        "            raise\n"
        "        return {}\n"
        "def narrow(base, access, rows):\n"
        "    try:\n"
        "        return access.fenced('carts', rows)\n"
        "    except LookupError:\n"
        "        return []\n"))
    assert _swallow_problems(scan) == [(6, "access.fenced"), (11, "helper")]


# --- owning a row is not a grant by itself (DRON A5, security review MED-2) -----------
#
# A package object that compares a row's owner key with the caller and acts
# on that alone is a second ownership path beside the engine: under
# "combining": "dron-1" (no implicit owner fallback) the engine refuses the
# owner and the object still lets them in. Every comparison of an owner key
# (owner_id, user_id, created_by) with something that is not a constant and
# not another row's owner key must sit in a function that also asks the
# engine (Access.can / visible / readable, or a `can_read` callable it was
# handed: owning the row narrows the engine's answer, never replaces it), or
# be classified here as not a grant to a caller, with the reason.

_OWNER_KEYS = frozenset({"owner_id", "user_id", "created_by"})
OWNER_COMPARISONS_NOT_GRANTS = {
    "app-banking/objects/system/bank_matcher.py::_candidates":
        "system object, no caller: keeps a match inside one owner's books",
    "app-banking/objects/system/bank_matcher.py::POST":
        "system object, no caller: keeps a match inside one owner's books",
    "app-billing/objects/system/gift_card_issue.py::_order_for_invoice":
        "system object, no caller: the order is the invoice's owner's",
    "app-disputes/objects/action/resolve_dispute.py::on_the_bill":
        "consistency: a payment belongs to the account that owns the dispute's order, which was read "
        "through Access.get; each payment is then asked Access.can",
    "app-mail-sync/objects/system/mail_sync.py::_prepare":
        "system object, no caller: rows of the mailbox's own owner",
    "app-shop/objects/system/shop_fulfillment.py::_order_for_invoice":
        "system object, no caller: the order is the invoice's owner's",
}


def _owner_key(node):
    """The owner key a ROW's value is read from, else None. The caller's
    own id (``identity["user_id"]``, ``request["_identity"].get(...)``) is
    the other side of a grant, not a row's key."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value in _OWNER_KEYS):
        return None if "identity" in ast.unparse(node.func.value) else node.args[0].value
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) \
            and node.slice.value in _OWNER_KEYS:
        return None if "identity" in ast.unparse(node.value) else node.slice.value
    if isinstance(node, ast.Call) and len(node.args) == 1 and isinstance(node.func, ast.Name) \
            and node.func.id in ("_text", "str", "text"):
        return _owner_key(node.args[0])
    return None


def _asks_the_engine(function) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Attribute) and node.attr in ("can", "visible", "readable"):
            return True
        if isinstance(node, ast.Name) and node.id == "can_read":
            return True
    return False


def owner_comparisons(source: str) -> list[tuple[int, str, bool]]:
    """(line, enclosing function, whether that function asks the engine)
    for each owner-key comparison with a non-constant that is not another
    owner key (comparing two rows' owners is a consistency check)."""
    found: list[tuple[int, str, bool]] = []

    def visit(node, function):
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Compare) and any(isinstance(op, (ast.Eq, ast.NotEq)) for op in child.ops):
                sides = [child.left, *child.comparators]
                keys = [_owner_key(side) for side in sides]
                others = [side for side, key in zip(sides, keys) if not key]
                if any(keys) and others and not all(isinstance(side, ast.Constant) for side in others):
                    found.append((child.lineno, inner.name if inner else "<module>",
                                  bool(inner) and _asks_the_engine(inner)))
            visit(child, inner)

    visit(ast.parse(source), None)
    return found


def test_no_package_object_grants_by_owner_id_alone():
    problems, classified_seen = [], set()
    for path in sorted(PACKAGES.glob("*/objects/**/*.py")):
        relative = path.relative_to(PACKAGES).as_posix()
        for line, function, asks in owner_comparisons(path.read_text()):
            key = f"{relative}::{function}"
            if key in OWNER_COMPARISONS_NOT_GRANTS:
                classified_seen.add(key)
            elif not asks:
                problems.append(f"{relative}:{line} ({function})")
    assert not problems, (
        "a package object compares a row's owner key with the caller and does not ask the "
        "permission engine in the same function, so owning the row grants by itself (under "
        "dron-1 the engine would refuse): AND it with Access.can / visible / readable, or "
        "classify it in OWNER_COMPARISONS_NOT_GRANTS with the reason it is no grant: "
        + ", ".join(problems))
    assert classified_seen == set(OWNER_COMPARISONS_NOT_GRANTS), (
        "classified but no longer found (remove the entry): "
        + ", ".join(sorted(set(OWNER_COMPARISONS_NOT_GRANTS) - classified_seen)))


def test_the_owner_comparison_scan_sees_a_bare_grant_and_a_narrowed_one():
    bare = ("def POST(request):\n"
            "    row = load()\n"
            "    if row.get('owner_id') != request['_identity']['user_id']:\n"
            "        return 403\n")
    narrowed = ("def POST(request, access):\n"
                "    row = load()\n"
                "    if _text(row.get('owner_id')) == user_id and access.can('update', 'x', row):\n"
                "        return 200\n")
    consistency = ("def check(order, invoice):\n"
                   "    return _text(invoice.get('owner_id')) != _text(order.get('owner_id'))\n")
    assert owner_comparisons(bare) == [(3, "POST", False)]
    assert owner_comparisons(narrowed) == [(3, "POST", True)]
    assert owner_comparisons(consistency) == []
