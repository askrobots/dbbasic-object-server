"""Read-only collection summaries for object sources.

Collections are a server-side view over object source files and permission
policy. They let tools such as Scroll show business/app groupings without
turning collection membership into a separate database table too early.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import object_files
import object_logs
import object_permission_store
import object_permissions
import object_state
from object_namespace import (
    ObjectSource,
    iter_object_sources,
    parse_user_object_id,
    validate_object_id,
)
from object_versions import DEFAULT_DATA_DIR

COLLECTIONS_DIR = "collections"
RECORDS_FILE = "records.tsv"


class InvalidCollectionNameError(ValueError):
    """Raised when a collection name is not safe for routes or storage."""


class CollectionNotFoundError(LookupError):
    """Raised when a collection has no objects or permission rules."""


@dataclass(frozen=True)
class CollectionObjectSummary:
    object_id: str
    path: str
    owner: str
    kind: str
    state_count: int
    has_logs: bool
    file_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "path": self.path,
            "owner": self.owner,
            "kind": self.kind,
            "state_count": self.state_count,
            "has_logs": self.has_logs,
            "file_count": self.file_count,
        }


def validate_collection_name(collection: str) -> bool:
    """Return True when a collection name is safe to use in a route."""
    return validate_object_id(collection)


def collection_for_object_id(object_id: str) -> str | None:
    """Infer the collection NAME an object id stands for.

    This decides which names are collections (collection_names,
    is_known_collection), and there a user object `u_<id>_<name>` still
    counts under whatever `<name>` starts with: record and schema routes
    for that name answer because of it, and that is left alone.

    It does not decide membership. A user object is no member of the
    collection its name spells: see _summaries_by_collection.
    """
    parsed = parse_user_object_id(object_id)
    if parsed is not None:
        _, name = parsed
        return name.split("_", 1)[0] if name else None

    return object_id.split("_", 1)[0] if object_id else None


def list_collections(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """Return summaries for all known source and permission collections."""
    sources = iter_object_sources(roots)
    policy = object_permission_store.load_policy(base_dir)
    summaries = _summaries_by_collection(sources, policy, base_dir=base_dir)
    return [summaries[name] for name in sorted(summaries)]


def list_user_object_groups(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """Return user objects summarised per owner, in owner-id order.

    `owner` is the user id as a string, as in GET /objects. There is no
    `permission` block: a user object answers to its owner (and to rules
    naming its object_id), not to any collection's rules.
    """
    groups: dict[int, list[CollectionObjectSummary]] = defaultdict(list)
    for source in iter_object_sources(roots):
        parsed = parse_user_object_id(source.object_id)
        if parsed is None:
            continue
        groups[parsed[0]].append(_object_summary(source, base_dir=base_dir))

    summaries = []
    for user_id in sorted(groups):
        objects = sorted(groups[user_id], key=lambda item: item.object_id)
        summaries.append({
            "owner": str(user_id),
            "object_count": len(objects),
            "file_count": sum(item.file_count for item in objects),
            "state_object_count": sum(1 for item in objects if item.state_count > 0),
            "log_object_count": sum(1 for item in objects if item.has_logs),
            "objects": [item.to_dict() for item in objects],
        })
    return summaries


def collection_names(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> set[str]:
    """Return exactly the names list_collections() would summarise.

    The same four sources in the same way (object ids, permission rules,
    records files, schema files), without building a summary per object.
    A summary reads every object's state file, lists its files and probes
    its logs, so asking list_collections() "which names exist" cost about
    36 ms on a 57-package install (160 objects) and the answer was thrown
    away. Nothing is cached here: every call reads the disk.
    """
    policy = object_permission_store.load_policy(base_dir)
    names = existing_collection_names(base_dir=base_dir, roots=roots)
    names.update(
        rule.collection
        for rule in policy.rules
        if rule.collection is not None and validate_collection_name(rule.collection)
    )
    return names


def existing_collection_names(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> set[str]:
    """The names that exist without the policy's say-so: an object id's first
    segment, a records file, a schema file. collection_names() adds the names
    the policy's rules mention, which proves nothing about whether a rule's
    collection exists; the policy warnings ask this instead."""
    names = {
        collection
        for collection in (
            collection_for_object_id(source.object_id) for source in iter_object_sources(roots)
        )
        if collection is not None
    }
    names.update(_iter_record_collections(base_dir))
    names.update(_iter_schema_collections(base_dir))
    return names


def is_known_collection(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> bool:
    """Return True exactly when `collection in collection_names(...)`.

    The membership question object_schemas.get_schema asks for every name
    that has no schema file, which the server asks on every site-route
    request (`site_hosts`), so it is answered by looking for this one name
    rather than by listing every name:

    - the policy is always loaded, first, so a policy file that cannot be
      parsed raises here exactly as it did when list_collections() answered;
    - a records file or a schema file is one lexists() each. The listing
      globs, and a glob reports any directory entry (a dangling symlink
      included), which is what lexists() answers. On a case-insensitive
      filesystem lexists() also answers yes for a differently-cased name
      the glob would have spelled the other way, so a hit is confirmed
      against the real directory entry;
    - object sources are scanned only for a name with no underscore: an
      object id contributes its first `_`-separated segment (see
      collection_for_object_id), which cannot contain one.

    No cache, so nothing to invalidate: a package installed or removed, a
    rule added, a records file created or deleted is seen by the next call.
    """
    if not validate_collection_name(collection):
        return False

    policy = object_permission_store.load_policy(base_dir)
    if any(rule.collection == collection for rule in policy.rules):
        return True

    base = Path(base_dir)
    if _entry_exists(base / COLLECTIONS_DIR / collection / RECORDS_FILE, collection, depth=2):
        return True
    if _entry_exists(base / "schemas" / f"{collection}.json", f"{collection}.json", depth=1):
        return True

    if "_" in collection:
        return False
    return any(
        collection_for_object_id(source.object_id) == collection
        for source in iter_object_sources(roots)
    )


def _entry_exists(path: Path, exact_name: str, *, depth: int) -> bool:
    """lexists(path), confirmed against the real spelling of the entry
    `depth` levels up from the end of the path (1 = the file itself, 2 =
    its directory). The confirmation only runs on a hit."""
    if not os.path.lexists(path):
        return False
    listed_in = path.parents[depth - 1]
    try:
        return exact_name in os.listdir(listed_in)
    except OSError:
        return False


def get_collection(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return one collection summary including object details."""
    if not validate_collection_name(collection):
        raise InvalidCollectionNameError(f"Invalid collection name: {collection}")

    sources = iter_object_sources(roots)
    policy = object_permission_store.load_policy(base_dir)
    summaries = _summaries_by_collection(
        sources,
        policy,
        base_dir=base_dir,
        include_objects=True,
    )
    try:
        return summaries[collection]
    except KeyError as exc:
        raise CollectionNotFoundError(f"Collection not found: {collection}") from exc


def _summaries_by_collection(
    sources: list[ObjectSource],
    policy: object_permissions.PermissionPolicy,
    *,
    base_dir: Path | str,
    include_objects: bool = False,
) -> dict[str, dict[str, Any]]:
    object_groups: dict[str, list[CollectionObjectSummary]] = defaultdict(list)
    for source in sources:
        collection = collection_for_object_id(source.object_id)
        if collection is None:
            continue
        if parse_user_object_id(source.object_id) is not None:
            # The name stays a collection; the object is not one of its
            # members. `u_1_tools_cli` used to be listed inside the system
            # collection `tools` (owners ["1", "system"]) beside that
            # collection's permission rules, which do not grant on it
            # (object_server._object_permission_decision). User objects are
            # summarised per owner by list_user_object_groups().
            object_groups.setdefault(collection, [])
            continue
        object_groups[collection].append(_object_summary(source, base_dir=base_dir))

    policy_collections = {
        rule.collection
        for rule in policy.rules
        if rule.collection is not None and validate_collection_name(rule.collection)
    }
    record_collections = set(_iter_record_collections(base_dir))
    schema_collections = set(_iter_schema_collections(base_dir))

    collection_names = (
        set(object_groups) | policy_collections | record_collections | schema_collections
    )
    summaries: dict[str, dict[str, Any]] = {}
    for collection in collection_names:
        objects = sorted(object_groups.get(collection, []), key=lambda item: item.object_id)
        summaries[collection] = _collection_summary(
            collection,
            objects,
            policy,
            has_records=collection in record_collections,
            has_schema=collection in schema_collections,
            include_objects=include_objects,
        )

    return summaries


def _object_summary(
    source: ObjectSource,
    *,
    base_dir: Path | str,
) -> CollectionObjectSummary:
    state = object_state.get_object_state(source.object_id, base_dir=base_dir)
    files = object_files.list_object_files(source.object_id, base_dir=base_dir)

    return CollectionObjectSummary(
        object_id=source.object_id,
        path=source.relative_path.as_posix(),
        owner=_object_owner(source.object_id),
        kind=source.kind,
        state_count=len(state),
        has_logs=_has_logs(source.object_id, base_dir=base_dir),
        file_count=len(files),
    )


def _collection_summary(
    collection: str,
    objects: list[CollectionObjectSummary],
    policy: object_permissions.PermissionPolicy,
    *,
    has_records: bool,
    has_schema: bool = False,
    include_objects: bool,
) -> dict[str, Any]:
    owners = sorted({item.owner for item in objects})
    kinds = Counter(item.kind for item in objects)
    summary = {
        "name": collection,
        "object_count": len(objects),
        "file_count": sum(item.file_count for item in objects),
        "state_object_count": sum(1 for item in objects if item.state_count > 0),
        "log_object_count": sum(1 for item in objects if item.has_logs),
        "has_records": has_records,
        "has_schema": has_schema,
        "owners": owners,
        "kinds": dict(sorted(kinds.items())),
        "permission": _permission_summary(collection, policy),
    }
    if include_objects:
        summary["objects"] = [item.to_dict() for item in objects]
    return summary


def _permission_summary(
    collection: str,
    policy: object_permissions.PermissionPolicy,
) -> dict[str, Any]:
    rules = [rule for rule in policy.rules if rule.collection == collection]
    actions = sorted({action for rule in rules for action in rule.actions})
    principals = sorted({rule.principal for rule in rules})
    return {
        "access_mode": policy.access_mode,
        "rule_count": len(rules),
        "allow_count": sum(1 for rule in rules if rule.effect == "allow"),
        "deny_count": sum(1 for rule in rules if rule.effect == "deny"),
        "actions": actions,
        "principals": principals,
    }


def _object_owner(object_id: str) -> str:
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return "system"
    user_id, _ = parsed
    return str(user_id)


def _has_logs(object_id: str, *, base_dir: Path | str) -> bool:
    log_dir = object_logs.object_log_dir(object_id, base_dir)
    if not log_dir.exists() or not log_dir.is_dir():
        return False

    if (log_dir / object_logs.LOG_FILE).is_file():
        return True

    return any(path.is_file() for path in log_dir.glob("log-*.tsv*"))


def _iter_schema_collections(base_dir: Path | str) -> list[str]:
    root = Path(base_dir) / "schemas"
    if not root.exists() or not root.is_dir():
        return []

    names = []
    for path in sorted(root.glob("*.json"), key=lambda item: item.as_posix()):
        name = path.stem
        if validate_collection_name(name):
            names.append(name)
    return names


def _iter_record_collections(base_dir: Path | str) -> list[str]:
    root = Path(base_dir) / COLLECTIONS_DIR
    if not root.exists() or not root.is_dir():
        return []

    # Not `root.glob(f"*/{RECORDS_FILE}")`: a glob whose last part is a plain
    # name answers exists() on Python 3.10-3.11 (a dangling records.tsv
    # symlink is missed) and lexists() on 3.12+ (it is listed). This is
    # lexists() on every version, which is what is_known_collection asks.
    try:
        with os.scandir(root) as entries:
            found = [
                root / entry.name / RECORDS_FILE
                for entry in entries
                if entry.is_dir() and os.path.lexists(os.path.join(entry.path, RECORDS_FILE))
            ]
    except OSError:
        return []

    names = []
    for path in sorted(found, key=lambda item: item.as_posix()):
        name = path.parent.name
        if validate_collection_name(name):
            names.append(name)
    return names
