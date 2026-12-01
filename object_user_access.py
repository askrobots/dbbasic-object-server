"""What a system or package object lets user code see and call.

Two module-level flags, read statically from the source (AST, never executed,
the same posture as ``HANDLES`` in object_handlers):

``USER_CALLABLE = True``
    User code (a sandboxed ``u_<uid>_*`` object, whether it runs for an HTTP
    request or for the daemon) may load and execute this object with
    ``_runtime.load_object``. Without it the load is refused. Default: not
    callable. The sandbox simulation (2026-12-01) showed user code running an
    admin-created object with side effects, and posting to the daemon's queue
    object; "system objects follow the usual permission rules" does not stop a
    call that never comes in over HTTP.
``LISTED = True``
    A non-admin user's ``GET /objects`` includes this system object. Without
    it they see only their own ``u_<id>_*`` objects. Default: unlisted. This
    is about discovery only, never access: an unlisted object is still
    reachable by whoever may already reach it.

Both defaults are the reversible choice: a package author who wants user code
to call an object adds one line; nothing is lost by starting closed.

Opting in is a statement that the object treats its caller as untrusted: it
must check ``request["_identity"]`` itself and expose nothing it would not hand
to any signed-in customer.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

USER_CALLABLE = "USER_CALLABLE"
LISTED = "LISTED"
FLAGS = (USER_CALLABLE, LISTED)

_CACHE: dict[str, tuple[int, int, frozenset[str]]] = {}
_CACHE_MAX = 4096


def declared_flags(path: Path | str) -> frozenset[str]:
    """Flags a source file sets to a literal True at module level."""
    key = os.fspath(path)
    try:
        stat = os.stat(key)
    except OSError:
        return frozenset()
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(key)
    if cached is not None and cached[:2] == stamp:
        return cached[2]
    try:
        with open(key, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
    except (OSError, SyntaxError, ValueError):
        found: frozenset[str] = frozenset()
    else:
        names = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            truthy = isinstance(value, ast.Constant) and value.value is True
            for target in targets:
                if isinstance(target, ast.Name) and target.id in FLAGS:
                    if truthy:
                        names.add(target.id)
                    else:
                        names.discard(target.id)  # a later non-True assignment wins
        found = frozenset(names)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = (stamp[0], stamp[1], found)
    return found


def is_user_callable(path: Path | str) -> bool:
    return USER_CALLABLE in declared_flags(path)


def is_listed(path: Path | str) -> bool:
    return LISTED in declared_flags(path)
