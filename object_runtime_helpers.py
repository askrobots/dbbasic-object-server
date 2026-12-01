"""Runtime helpers injected into every Python object: ``_files`` and ``_runtime``.

Objects written for the previous object server call ``_files.put/get/list/
delete`` and ``_runtime.load_object(object_id)``; both are provided here with
the same method names and return shapes, under this server's security rules
(see docs/object-authoring.md "Runtime Helpers"). ``PythonObject`` injects them,
so they behave identically in-process, in warm pool workers and in spawned
children.
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import object_files
import object_user_access
from object_namespace import parse_user_object_id, resolve_object_id, validate_object_id
from object_versions import DEFAULT_DATA_DIR

MAX_OBJECT_FILE_BYTES_ENV = "DBBASIC_MAX_OBJECT_FILE_BYTES"
DEFAULT_MAX_OBJECT_FILE_BYTES = 1_048_576

# Nested object executions allowed on one call chain (the outermost request
# counts as 1). Self-calls and A -> B -> A loops stop with CompositionDepthError.
MAX_COMPOSITION_DEPTH = 8

_USERISH_RE = re.compile(r"^u_(\d+)_")


def max_object_file_bytes() -> int:
    """Per-file size limit for ``_files.put`` (same knob as the HTTP file API)."""
    raw = os.environ.get(MAX_OBJECT_FILE_BYTES_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_OBJECT_FILE_BYTES
    except ValueError:
        return DEFAULT_MAX_OBJECT_FILE_BYTES
    return value if value >= 0 else DEFAULT_MAX_OBJECT_FILE_BYTES


class ObjectFileStore:
    """Per-object file storage bound to ONE object id (``_files``).

    Files live in ``<data dir>/files/<object_id>/`` and are the same files the
    HTTP object-file API serves. All path safety is ``object_files``'.
    """

    def __init__(self, object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR):
        if not validate_object_id(object_id):
            raise ValueError(f"Invalid object ID: {object_id!r}")
        self.object_id = object_id
        self.base_dir = Path(base_dir)

    @property
    def files_dir(self) -> Path:
        """The object's directory (created on first access)."""
        path = object_files.object_files_dir(self.object_id, self.base_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def put(self, filename: str, content: bytes) -> None:
        """Store (or replace) a file. Raises ValueError for a bad name or size."""
        if not isinstance(content, (bytes, bytearray)):
            raise TypeError("_files.put content must be bytes")
        try:
            object_files.write_object_file(
                self.object_id,
                filename,
                bytes(content),
                self.base_dir,
                overwrite=True,
                max_bytes=max_object_file_bytes(),
            )
        except (TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid filename: {filename!r}") from exc

    def get(self, filename: str) -> bytes:
        """Return a file's bytes; FileNotFoundError when it does not exist."""
        try:
            data, _meta = object_files.read_object_file(self.object_id, filename, self.base_dir)
        except (TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid filename: {filename!r}") from exc
        return data

    def delete(self, filename: str) -> None:
        """Delete a file; deleting a missing file is not an error."""
        try:
            object_files.delete_object_file(self.object_id, filename, self.base_dir)
        except object_files.ObjectFileNotFoundError:
            return
        except (TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid filename: {filename!r}") from exc

    def list(self) -> list[dict[str, Any]]:
        """Return ``[{"name", "size", "modified"}, ...]`` for this object's files."""
        return object_files.list_object_files(self.object_id, self.base_dir)

    def exists(self, filename: str) -> bool:
        try:
            self.get(filename)
        except FileNotFoundError:
            return False
        return True


class CompositionError(RuntimeError):
    """Base class for ``_runtime.load_object`` refusals."""


class CompositionDeniedError(CompositionError, PermissionError):
    """A user-namespace object tried to load another user's object."""


class CompositionNotFoundError(CompositionError, LookupError):
    """The requested object id does not resolve to an object."""


class CompositionDepthError(CompositionError):
    """Nested object executions exceeded MAX_COMPOSITION_DEPTH."""


_depth = threading.local()


@contextmanager
def execution_frame(object_id: str) -> Iterator[None]:
    """Count one object execution on this thread's call chain."""
    current = getattr(_depth, "value", 0)
    if current >= MAX_COMPOSITION_DEPTH:
        raise CompositionDepthError(
            f"Object call depth limit ({MAX_COMPOSITION_DEPTH}) exceeded while "
            f"executing {object_id}; check for an object calling itself."
        )
    _depth.value = current + 1
    try:
        yield
    finally:
        _depth.value = current


def _user_namespace(object_id: str) -> str | None:
    """User id this id looks like it belongs to, or None. Deliberately loose:
    anything starting ``u_<digits>_`` counts, even if the strict id regex
    would not parse it, so an odd spelling can never dodge the rule."""
    parsed = parse_user_object_id(object_id)
    if parsed:
        return str(parsed[0])
    match = _USERISH_RE.match(object_id)
    return match.group(1) if match else None


def _path_namespace(path: Path) -> str | None:
    """User id when a resolved source lives under a ``users/<uid>/`` directory."""
    parts = path.parts
    for index in range(len(parts) - 2):
        if parts[index] == "users" and parts[index + 1].isdigit():
            return parts[index + 1]
    return None


class ObjectComposer:
    """``_runtime``: lets one object load another (composition).

    Rule (fail closed): a user-namespace object (``u_<uid>_...``) may load
    objects in its own namespace or non-user (system/package) objects that
    opt in with a module-level ``USER_CALLABLE = True`` (object_user_access),
    never ``u_<other>_*`` and never an object that has not opted in. Non-user objects may load anything. Loading never skips
    the callee's own checks: ``execute`` on the result counts toward the depth
    limit, and a locked check may not run objects at all.
    """

    def __init__(self, caller_object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR):
        self.caller_object_id = caller_object_id
        self.base_dir = Path(base_dir)

    def load_object(self, object_id: str, *_ignored: Any, **_ignored_kw: Any):
        """Return a loaded object (``.execute(method, payload)``, ``.state_manager``,
        ``.file_manager``, ``.logger``, ``.object_id``) for an object id.

        A user-namespace target is never loaded into this process: the caller
        gets an ``object_sandbox.SandboxedObject`` whose ``execute`` runs the
        code in an isolated worker (docs/runtime-contract.md "User Object
        Isolation")."""
        path = self.resolve(object_id)

        import object_sandbox

        if object_sandbox.is_user_code(object_id, path):
            return object_sandbox.SandboxedObject(path=path, object_id=object_id, base_dir=self.base_dir)

        from python_object_runtime import PythonObject

        return PythonObject(path=path, object_id=object_id, base_dir=self.base_dir)

    def resolve(self, object_id: str) -> Path:
        """Apply every load rule and return the target's source path.

        Shared by ``load_object`` and the sandbox's ``_runtime`` proxy, so the
        namespace rule is enforced by one piece of code for both."""
        import object_records  # lazy: sits below object_execution

        running = object_records.in_locked_check()
        if running is not None:
            raise object_records.LockedCheckWriteError(
                f"Locked check {running!r} tried to load object {object_id!r}; a check only reads."
            )
        if not isinstance(object_id, str) or not validate_object_id(object_id):
            raise CompositionNotFoundError(
                f"_runtime.load_object takes an object id, got {object_id!r}"
            )

        caller_ns = _user_namespace(self.caller_object_id)
        target_ns = _user_namespace(object_id)
        if caller_ns is not None and target_ns is not None and target_ns != caller_ns:
            raise CompositionDeniedError(
                f"Object {self.caller_object_id} may not load {object_id}: "
                "it belongs to another user's namespace."
            )

        path = resolve_object_id(object_id)
        if path is None or not path.exists():
            raise CompositionNotFoundError(f"Object not found: {object_id}")
        resolved_ns = _path_namespace(path)
        if caller_ns is not None and resolved_ns is not None and resolved_ns != caller_ns:
            raise CompositionDeniedError(
                f"Object {self.caller_object_id} may not load {object_id}: "
                "it belongs to another user's namespace."
            )
        if caller_ns is not None and resolved_ns is None and not object_user_access.is_user_callable(path):
            raise CompositionDeniedError(
                f"Object {self.caller_object_id} may not load {object_id}: it is a system "
                f"object that does not allow user code to call it (its source must set "
                f"{object_user_access.USER_CALLABLE} = True to opt in)."
            )
        return path
