"""DBBASIC package manifest discovery, dry-run planning, and gated installs.

Packages are installable bundles of objects, schemas, permissions, seed data,
and migrations. Installs are intentionally conservative: object and schema files
can be created or replaced, seed files can be created, and permissions/migrations
wait for explicit merge/run semantics.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import object_attention
import object_collections
import object_namespace
import object_package_baselines
import object_permission_store
import object_permissions
import object_reconciles
import object_record_changes
import object_records
import object_replication
import object_replication_journal
import object_schemas
import object_source
import object_state
from object_namespace import get_object_roots, object_id_from_path, resolve_object_id, validate_object_id
from object_versions import DEFAULT_DATA_DIR

PACKAGES_DIR = "packages"
MANIFEST_FILE = "dbbasic-package.json"
# The DRON this server reads (docs/dron.md, "Versioning"): a manifest's
# optional `dron` key may name this version or an earlier minor of the same
# major. Raise it with every change to the files in dron/.
DRON_VERSION = "0.3"
_DRON_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
PACKAGE_MIGRATIONS_DIR = "package_migrations"

_PACKAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_MIGRATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# A package's `schedules` become task_* rows in the scheduler trigger's
# state, which is where object_daemon.process_scheduler reads them from.
# Before this existed, every recurring pass on a running server had been
# hand-entered into that state and appeared NOWHERE in the repository, so
# rebuilding a box silently lost its daily work -- exactly what the
# scheduler object's own docstring warns about. A schedule is part of what
# an app IS, so it ships with the app.
SCHEDULER_OBJECT_ID = "scheduler"
_TASK_KEY_PREFIX = "task_"
_SCHEDULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SCHEDULE_TYPES = ("cron", "onetime")
_SCHEDULE_METHODS = ("POST", "GET", "PUT", "DELETE")
# Fields the daemon stamps back onto a task as it runs. An install must
# never touch them: they are the record of what actually happened, and a
# package upgrade is not a reason to forget it (doctrine #8 -- independent
# evidence is never edited).
_SCHEDULE_RUNTIME_FIELDS = ("next_run", "last_run", "run_count")

# A package's `nav` entries become rows in the `nav_entries` collection,
# which is where every navigation surface reads its doors from.
# Before this existed there were THREE hand-maintained lists of the same
# apps -- a JS array in site_nav, a Python tuple in site_home, and a
# collection->URL map for search hits -- and they had already drifted:
# 25 entries, 21 entries, and no mention at all of shop, intake, billing,
# timers, banking, shipping, receiving or payments. A door is part of what
# an app IS, so it ships with the app, exactly like its schedule.
NAV_COLLECTION = "nav_entries"
_NAV_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_NAV_SURFACES = ("public", "member", "operator", "hidden")
_NAV_DEFAULT_GROUP = "Apps"
_NAV_DEFAULT_ORDER = 100
# What the package OWNS: reinstalling restates every one of these.
_NAV_PACKAGE_FIELDS = ("label", "path", "blurb", "group", "surface", "order")
# What the OPERATOR owns. The package says what an app is; the operator
# says what they want to see. An install never touches this column, for
# the same reason it never restarts a paused schedule (doctrine #8 --
# somebody else's deliberate decision is not an install's to revert).
_NAV_OPERATOR_FIELDS = ("operator_hidden",)

# A package's `attention` entries become rows in the `attention_sources`
# collection, which is where the daemon's rollup pass reads its list of
# providers from and how a surface learns that a queue exists at all.
# Third use of the pattern that fixed cron (`schedules`) and navigation
# (`nav`), and for the same reason: this server is built out of gates and
# derived states, every one of which produces a queue of things a machine
# deliberately refused to decide -- scans `extracted`, time `submitted`,
# invoices overdue, bank lines unmatched. It has been computing those
# queues all along and throwing them away at the end of each pass;
# `system_scan_processor` literally returns a field named
# `needing_a_human` and nothing reads it. Only the package that owns a
# domain can honestly say what "needs a human" means in it, so the
# declaration ships with the app.
ATTENTION_COLLECTION = "attention_sources"
_ATTENTION_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ATTENTION_COLLECTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ATTENTION_SEVERITIES = ("normal", "warning", "urgent")
_ATTENTION_DEFAULT_GROUP = "Apps"
_ATTENTION_DEFAULT_SEVERITY = "normal"
# What the package OWNS: reinstalling restates every one of these.
_ATTENTION_PACKAGE_FIELDS = ("object_id", "collection", "where", "detail", "reads",
                             "label", "path", "nav_id", "group", "severity")
# Written (and shown in a plan) only when set, or when clearing a value a
# previous version set: a provider entry with no `reads` plans and writes
# exactly as it always has.
_ATTENTION_OPTIONAL_FIELDS = ("collection", "where", "detail", "reads")
# What the OPERATOR owns. A deployment that does not care about a queue
# silences it here rather than by editing somebody else's manifest, and an
# install never writes this column -- same posture as nav's
# `operator_hidden` and a paused schedule (doctrine #8).
_ATTENTION_OPERATOR_FIELDS = ("operator_muted",)


class InvalidPackageIdError(ValueError):
    """Raised when a package id is not safe for routes or storage."""


class PackageNotFoundError(LookupError):
    """Raised when a package directory or manifest is missing."""


class InvalidPackageManifestError(ValueError):
    """Raised when a package manifest is invalid."""


class PackageInstallError(RuntimeError):
    """Raised when a package install would be unsafe or unsupported."""


def validate_package_id(package_id: str) -> bool:
    """Return True when a package id is route-safe."""
    if not isinstance(package_id, str):
        return False
    return bool(_PACKAGE_ID_RE.fullmatch(package_id))


def list_packages(
    *,
    root: Path | str = PACKAGES_DIR,
) -> list[dict[str, Any]]:
    """Return package summaries for all package manifests under root."""
    packages_root = Path(root)
    if not packages_root.exists() or not packages_root.is_dir():
        return []

    packages = []
    for path in sorted(packages_root.iterdir(), key=lambda item: item.name):
        if not path.is_dir() or not validate_package_id(path.name):
            continue
        manifest_path = path / MANIFEST_FILE
        if manifest_path.is_file():
            packages.append(_package_summary(_load_package(path.name, path)))
    return packages


def with_install_state(
    packages: Iterable[Mapping[str, Any]],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """Package summaries with `installed` and `installed_version` added.

    A summary's `status` is "available": the package is in the catalog, which
    says nothing about this box (kept as it was, for clients that read it).
    Whether it is installed is what package_status and /admin/status already
    mean by it: the package has a recorded baseline under package_baselines,
    the only record of an install, and the baseline names the version
    installed (which can differ from the version the catalog now offers). One
    pass over the baseline directory answers for every package (each baseline
    file is parsed once); no package's files or objects are scanned.
    """
    baselines = object_package_baselines.list_baselines(base_dir=base_dir)
    out = []
    for package in packages:
        baseline = baselines.get(str(package["id"]))
        entry = dict(package)
        entry["installed"] = baseline is not None
        version = baseline.get("version") if baseline is not None else None
        entry["installed_version"] = version if isinstance(version, str) else None
        out.append(entry)
    return out


def get_package(
    package_id: str,
    *,
    root: Path | str = PACKAGES_DIR,
) -> dict[str, Any]:
    """Return one normalized package manifest."""
    package_dir = _package_dir(package_id, root)
    return _load_package(package_id, package_dir)


DATA_DIR_ENV = "DBBASIC_DATA_DIR"


def resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    """The data directory an install should write to.

    An explicit `base_dir` always wins. Otherwise the ENVIRONMENT decides,
    because `DBBASIC_DATA_DIR` is the one authoritative statement of where
    this server's data lives -- it is what the server itself reads, what
    every package object reads, and what the systemd unit sets.

    This used to fall straight through to the literal "data", ignoring the
    environment even when it was set to somewhere else entirely. The result
    was the worst shape a bug can take: an install that reported
    `"status": "written"` for every schema and seed, having written them
    into a freshly created `./data` beside the checkout that nothing reads.
    Nothing failed, nothing warned, and the package was simply absent from
    the running server. Hit twice in one afternoon on a box whose layout was
    well understood, which is the argument for fixing the default rather
    than remembering harder.

    Callers that genuinely want a relative "data" can still ask for it by
    name; what they can no longer do is get it by accident.
    """
    if base_dir is not None:
        return Path(base_dir)
    return Path(os.environ.get(DATA_DIR_ENV) or DEFAULT_DATA_DIR)


def dry_run_package(
    package_id: str,
    *,
    root: Path | str = PACKAGES_DIR,
    base_dir: Path | str | None = None,
    object_roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return a non-mutating package install plan."""
    package_dir = _package_dir(package_id, root)
    package = _load_package(package_id, package_dir)
    base = resolve_base_dir(base_dir)

    warnings: list[str] = []
    objects = [
        _object_change(entry, package_dir=package_dir, object_roots=object_roots, warnings=warnings)
        for entry in package["objects"]
    ]
    schemas = [
        _schema_change(entry, package_dir=package_dir, base_dir=base, warnings=warnings)
        for entry in package["schemas"]
    ]
    permissions = [
        _permission_change(
            entry,
            package_id=package_id,
            package_dir=package_dir,
            base_dir=base,
            warnings=warnings,
        )
        for entry in package["permissions"]
    ]
    # What the install would do to rules ALREADY in the policy: the ones this
    # package no longer ships (see _permission_retractions). A fragment that
    # cannot be read has already put its warning above; an unreadable policy
    # is the install's error to raise, as it is for the merge counts.
    permission_retractions: list[dict[str, Any]] = []
    try:
        shipped_rules, retracted_rules = _package_permission_rules(
            package, package_dir, package_id=package_id)
        permission_retractions, _ = _plan_permission_retractions(
            package_id,
            shipped=shipped_rules,
            retracted=retracted_rules,
            baseline=object_package_baselines.load_baseline(package_id, base_dir=base),
            policy=object_permission_store.load_policy(base),
            base_dir=base,
        )
    except PackageInstallError as exc:
        if str(exc) not in warnings:
            warnings.append(str(exc))
    except ValueError:
        pass
    seed = [
        _seed_change(entry, package_dir=package_dir, base_dir=base, warnings=warnings)
        for entry in package["seed"]
    ]
    migrations = [
        _migration_change(entry, package=package_id, package_dir=package_dir, base_dir=base, warnings=warnings)
        for entry in package["migrations"]
    ]
    # A schedule may name an object this same install is about to write, so
    # "does the target exist" is asked of the union of what is already
    # resolvable and what this package provides -- not of the server as it
    # stands right now.
    existing_tasks = _load_scheduler_tasks(base)
    installable_object_ids = {entry["id"] for entry in package["objects"]}
    roots_for_lookup = list(object_roots) if object_roots is not None else get_object_roots()
    for entry in package["schedules"] + package["attention"]:
        if not entry["object_id"] or entry["object_id"] in installable_object_ids:
            continue
        if resolve_object_id(entry["object_id"], roots_for_lookup) is not None:
            installable_object_ids.add(entry["object_id"])
    schedules = [
        _schedule_change(
            entry,
            existing=existing_tasks,
            installable_object_ids=installable_object_ids,
            warnings=warnings,
        )
        for entry in package["schedules"]
    ]
    # Nav entries are compared against what is already registered, which
    # is how "two packages claim one door" becomes visible before either
    # of them lands. A missing nav_entries collection reads as "nothing
    # registered yet", so the plan is create-everything rather than an
    # error -- app-nav is not a dependency of being installable.
    registered_nav = _load_nav_entries(base, roots=object_roots) or {}
    nav = [
        _nav_change(entry, existing=registered_nav, package_id=package_id, warnings=warnings)
        for entry in package["nav"]
    ]
    # Attention sources compare the same way nav entries do, and against
    # the same missing-collection posture: app-nav absent reads as
    # "nothing declared yet" rather than an error, because a package must
    # not fail to install because the home screen is not installed.
    registered_attention = _load_attention_sources(base, roots=object_roots) or {}
    # A declared count is aimed at a collection the way a provider is aimed
    # at an object, and it is asked the same question: will it exist once
    # this install is done -- this package's own schemas, or one already
    # installed here.
    installable_collections = {entry["collection"] for entry in package["schemas"]}
    attention = [
        _attention_change(
            entry,
            existing=registered_attention,
            package_id=package_id,
            installable_object_ids=installable_object_ids,
            installable_collections=installable_collections,
            base_dir=base,
            warnings=warnings,
        )
        for entry in package["attention"]
    ]

    return {
        "package": _package_summary(package),
        "mode": "dry_run",
        "install_enabled": False,
        "safe_to_install": not warnings,
        # WHERE, resolved and absolute. Every entry below reports a
        # `destination` relative to this, and a status of "written" means
        # nothing at all without knowing which tree it was written into --
        # an install can succeed completely into a directory the running
        # server does not read.
        "data_dir": str(base.resolve()),
        "objects": objects,
        "schemas": schemas,
        "permissions": permissions,
        "permission_retractions": permission_retractions,
        "seed": seed,
        "migrations": migrations,
        "schedules": schedules,
        "nav": nav,
        "attention": attention,
        "warnings": warnings,
    }


def _refuse_on_fenced_box(base: Path | str) -> None:
    """A fenced box (replication: another box is the primary now) takes no
    install at all. Its replicated seeds would be refused one by one while
    the objects, schemas, unreplicated seeds and the package record went
    in: a half install on a box whose writes belong on the new primary."""
    import json

    import object_replication_journal

    # Read the file only, with no lock: a box that never replicated must not
    # gain a replication directory (or lock file) from an install.
    path = object_replication_journal.replication_dir(base) / object_replication_journal.STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return  # never replicated
    except (OSError, ValueError) as exc:
        # Unreadable: whether this box is fenced cannot be told, so no
        # install (as every other fenced check, it fails closed).
        raise PackageInstallError(
            f"{path} cannot be read ({exc}), so whether this box is fenced cannot be told; "
            "fix that file first") from exc
    if not isinstance(state, dict):
        raise PackageInstallError(
            f"{path} is not a replication state, so whether this box is fenced cannot be "
            "told; fix that file first")
    if state.get("role") == object_replication_journal.ROLE_FENCED:
        fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
        raise PackageInstallError(
            f"this box is fenced: {fenced_by.get('primary') or 'another box'} is the primary "
            "now; install packages there")


def install_package(
    package_id: str,
    *,
    root: Path | str = PACKAGES_DIR,
    base_dir: Path | str | None = None,
    object_roots: Iterable[Path] | None = None,
    allow_replace: bool = False,
    force: bool = False,
    before_write: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Install a package using the conservative public write contract.

    On an upgrade (an object/schema that already exists), writes are no
    longer blind: each artifact is three-way compared against its recorded
    baseline (see object_package_baselines) and its live content. Pristine
    artifacts fast-forward, customized-but-unchanged artifacts are kept, and
    genuine conflicts are parked as pending-reconcile records (never
    overwritten) unless force=True. See docs/upgrade-and-customization.md
    (Rule 1: Reconcile, Don't Replace).
    """
    # force implies allow_replace: forcing only makes sense when you may
    # touch existing artifacts, so the replace-without-allow_replace blocker
    # still applies unless force is also set.
    allow_replace = allow_replace or force
    roots = list(object_roots) if object_roots is not None else get_object_roots()
    if not roots:
        raise PackageInstallError("Package installs require at least one object root")

    package_dir = _package_dir(package_id, root)
    package = _load_package(package_id, package_dir)
    base = resolve_base_dir(base_dir)
    _refuse_on_fenced_box(base)
    plan = dry_run_package(package_id, root=root, base_dir=base, object_roots=roots)

    blockers = _install_blockers(plan, package=package, allow_replace=allow_replace)
    if blockers:
        raise PackageInstallError("; ".join(blockers))

    object_writes = []
    for entry, planned in zip(package["objects"], plan["objects"], strict=True):
        source = _package_file(package_dir, entry["path"])
        existing = resolve_object_id(entry["id"], roots)
        # An object that already exists stays where it lives -- a customized
        # object must not be yanked out of the override root by an upgrade.
        #
        # A NEW object goes to the LAST root, which is the base/system root:
        # get_object_roots() returns [override, base] in LOOKUP order, so
        # roots[0] is the override root, and installing there was silently
        # wrong. object_namespace.get_base_object_roots says so directly --
        # "the root packages install into and reconcile against ... the
        # pristine, upgradeable copy" -- but this line used roots[0] and
        # contradicted it. The consequence was not cosmetic: iter_object_sources
        # labels anything under the override root kind="override", and
        # object_handlers.build_index indexes ONLY kind=="system" (Decision 2,
        # user-authored handlers deferred). So every package-installed object
        # declaring HANDLES installed successfully, reported "written", and
        # then never received a single event.
        #
        # With one root configured (no overrides) this is the same root it
        # always was.
        destination_root = (_root_for_path(existing, roots) if existing is not None
                            else roots[-1])
        if destination_root is None:
            raise PackageInstallError(f"Existing object is outside configured object roots: {entry['id']}")
        destination = existing or _object_destination(entry, destination_root)
        _ensure_inside(destination, destination_root, label="object")
        try:
            mapped_id = object_id_from_path(destination, destination_root)
        except ValueError as exc:
            raise PackageInstallError(
                f"Package object path is not a valid object destination: {entry['path']}"
            ) from exc
        if mapped_id != entry["id"]:
            raise PackageInstallError(
                f"Package object path does not map to object id {entry['id']}: {entry['path']}"
            )
        object_writes.append((planned, destination, destination_root, source.read_bytes()))

    schema_writes = []
    for entry, planned in zip(package["schemas"], plan["schemas"], strict=True):
        source = _package_file(package_dir, entry["path"])
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PackageInstallError(f"Package schema contains invalid JSON: {entry['path']}") from exc
        try:
            normalized = object_schemas.normalize_declaration(entry["collection"], payload)
        except ValueError as exc:
            raise PackageInstallError(f"Package schema is invalid: {entry['path']}: {exc}") from exc
        _refuse_guard_principal_without_dron_0_3(package_id, package_dir, entry["path"], normalized)
        schema_writes.append((entry, planned, normalized))

    seed_writes = []
    for entry, planned in zip(package["seed"], plan["seed"], strict=True):
        source = _package_file(package_dir, entry["path"])
        destination = base / "collections" / entry["collection"] / "records.tsv"
        _ensure_inside(destination, base / "collections", label="seed")
        seed_writes.append((entry, planned, destination, source.read_bytes()))

    permission_writes = []
    for entry, planned in zip(package["permissions"], plan["permissions"], strict=True):
        rules = _load_permission_rules(package_dir, entry, package_id=package_id)
        permission_writes.append((planned, rules))
    shipped_rules, retracted_rules = _package_permission_rules(
        package, package_dir, package_id=package_id)

    restore_point = before_write(plan) if before_write is not None else None

    existing_baseline = object_package_baselines.load_baseline(package_id, base_dir=base) or {}
    base_objects = existing_baseline.get("objects") or {}
    base_schemas = existing_baseline.get("schemas") or {}
    base_schema_bodies = existing_baseline.get("schema_bodies") or {}
    baseline_version = existing_baseline.get("version")

    reconciles: list[str] = []
    new_baseline_objects: dict[str, str] = {}
    new_baseline_schemas: dict[str, str] = {}
    new_baseline_schema_bodies: dict[str, Any] = {}

    installed_objects = []
    for planned, destination, destination_root, content in object_writes:
        object_id = planned["id"]
        extra: dict[str, Any] = {}

        if planned["action"] == "create":
            _write_file_atomic_bytes(destination, content)
            status = "written"
            new_baseline_objects[object_id] = object_package_baselines.sha256_text(content.decode("utf-8"))
        else:
            new_text = content.decode("utf-8")
            new_sha = object_package_baselines.sha256_text(new_text)
            live_text = object_source.get_object_source(object_id, roots)
            live_sha = object_package_baselines.sha256_text(live_text)
            old_sha = base_objects.get(object_id)

            if live_sha == new_sha:
                status = "unchanged"
                new_baseline_objects[object_id] = new_sha
            elif old_sha is not None and live_sha == old_sha:
                _write_file_atomic_bytes(destination, content)
                status = "updated"
                new_baseline_objects[object_id] = new_sha
            elif old_sha is not None and new_sha == old_sha:
                status = "kept"
                new_baseline_objects[object_id] = old_sha
            elif force:
                _write_file_atomic_bytes(destination, content)
                status = "forced"
                new_baseline_objects[object_id] = new_sha
            else:
                rec = object_reconciles.create_reconcile(
                    package=package_id,
                    target_version=package["version"],
                    baseline_version=baseline_version,
                    artifact={"kind": "object", "id": object_id},
                    mine=live_text,
                    theirs=new_text,
                    base_sha=old_sha,
                    base_dir=base,
                )
                reconciles.append(rec["id"])
                status = "conflict"
                extra["reconcile_id"] = rec["id"]
                new_baseline_objects[object_id] = old_sha if old_sha is not None else live_sha

        installed_objects.append(
            {
                **planned,
                "status": status,
                "destination": _relative_display_path(destination, destination_root),
                **extra,
            }
        )

    installed_schemas = []
    for entry, planned, normalized in schema_writes:
        collection = entry["collection"]
        new_sha = object_package_baselines.canonical_schema_hash(normalized)
        extra: dict[str, Any] = {}

        live = None
        if planned["action"] == "replace":
            try:
                live = object_schemas.get_schema(collection, base_dir=base, roots=roots)
            except object_schemas.SchemaNotFoundError:
                live = None

        if live is None:
            object_schemas.replace_schema(collection, normalized, base_dir=base)
            status = "written"
            new_baseline_schemas[collection] = new_sha
            new_baseline_schema_bodies[collection] = normalized
        else:
            live_sha = object_package_baselines.canonical_schema_hash(live)
            old_sha = base_schemas.get(collection)
            base_body = base_schema_bodies.get(collection)

            if live_sha == new_sha:
                status = "unchanged"
                new_baseline_schemas[collection] = new_sha
                new_baseline_schema_bodies[collection] = normalized
            elif old_sha is not None and live_sha == old_sha:
                object_schemas.replace_schema(collection, normalized, base_dir=base)
                status = "updated"
                new_baseline_schemas[collection] = new_sha
                new_baseline_schema_bodies[collection] = normalized
            elif old_sha is not None and new_sha == old_sha:
                status = "kept"
                new_baseline_schemas[collection] = old_sha
                new_baseline_schema_bodies[collection] = normalized
            elif force:
                object_schemas.replace_schema(collection, normalized, base_dir=base)
                status = "forced"
                new_baseline_schemas[collection] = new_sha
                new_baseline_schema_bodies[collection] = normalized
            elif base_body is not None:
                # Customized AND shipped changed: try a field-union merge
                # before parking a conflict (Rule 3: schemas are additive,
                # so a same-named field changed on both sides is the only
                # real conflict -- see docs/upgrade-and-customization.md).
                merged, collisions = object_schemas.merge_schema_fields(base_body, live, normalized)
                if not collisions:
                    object_schemas.replace_schema(collection, merged, base_dir=base)
                    status = "merged"
                    new_baseline_schemas[collection] = new_sha
                    new_baseline_schema_bodies[collection] = normalized
                else:
                    rec = object_reconciles.create_reconcile(
                        package=package_id,
                        target_version=package["version"],
                        baseline_version=baseline_version,
                        artifact={"kind": "schema", "collection": collection},
                        mine=json.dumps(live, indent=2, sort_keys=True),
                        theirs=json.dumps(normalized, indent=2, sort_keys=True),
                        base_sha=old_sha,
                        base_dir=base,
                        collisions=collisions,
                    )
                    reconciles.append(rec["id"])
                    status = "conflict"
                    extra["reconcile_id"] = rec["id"]
                    extra["collisions"] = collisions
                    new_baseline_schemas[collection] = old_sha if old_sha is not None else live_sha
                    new_baseline_schema_bodies[collection] = base_body
            else:
                # No base schema body on record (baseline predates this
                # feature, or was never stamped): fall back to parking a
                # conflict, unchanged from prior behavior.
                rec = object_reconciles.create_reconcile(
                    package=package_id,
                    target_version=package["version"],
                    baseline_version=baseline_version,
                    artifact={"kind": "schema", "collection": collection},
                    mine=json.dumps(live, indent=2, sort_keys=True),
                    theirs=json.dumps(normalized, indent=2, sort_keys=True),
                    base_sha=old_sha,
                    base_dir=base,
                )
                reconciles.append(rec["id"])
                status = "conflict"
                extra["reconcile_id"] = rec["id"]
                new_baseline_schemas[collection] = old_sha if old_sha is not None else live_sha
                if base_body is not None:
                    new_baseline_schema_bodies[collection] = base_body

        installed_schemas.append(
            {
                **planned,
                "status": status,
                "destination": f"schemas/{collection}.json",
                **extra,
            }
        )

    installed_seed = []
    seed_warnings: list[str] = []
    # Which seed ids each collection already held BEFORE this install wrote
    # anything: the rows an upgrade may refresh, as against the rows this
    # install just created (see _reconcile_seed_rows).
    seed_preexisting: dict[str, set[str]] = {}
    for entry, planned, _destination, _content in seed_writes:
        if planned.get("installed"):
            try:
                seed_preexisting.setdefault(entry["collection"], set()).update(
                    str(row.get("id") or "")
                    for row in object_records.read_collection_records(
                        entry["collection"], base_dir=base))
            except Exception:  # noqa: BLE001 -- unreadable: nothing is refreshed
                seed_preexisting.setdefault(entry["collection"], set())
    for entry, planned, destination, content in seed_writes:
        if object_replication.follows(entry["collection"]):
            # A follower holds this collection read-only: its rows are the
            # primary's, seed rows included (they arrive as the primary's
            # entries, or in its snapshot). The schema above is installed, as
            # it must be: schemas are not replicated. Nothing is written here.
            installed_seed.append({
                **planned, "status": "skipped",
                "reason": "this box is a follower for this collection; its rows come from "
                          "the primary",
                "destination": f"collections/{entry['collection']}/records.tsv",
            })
            continue
        # Seed into a collection that already holds records: MERGE by id rather
        # than skip. Add only the seed rows whose id isn't already present;
        # existing rows (live data, possibly customized) are never touched. This
        # is what lets several packages each seed a SHARED collection
        # (views/site_routes) -- previously only the first-installed package's
        # seed landed and every later one was skipped (needing manual inserts).
        # A fresh collection (no records yet) still takes the whole seed file.
        if planned.get("installed"):
            added, rejected = _merge_seed_rows(
                entry["collection"], content, base_dir=base, package_id=package_id
            )
            reason = (
                f"merged {added} new row(s); existing preserved"
                if added else "collection already has these rows; preserved"
            )
            if rejected:
                reason = (
                    f"merged {added} new row(s); {len(rejected)} seed row(s) refused "
                    f"by the collection and not merged (see rejected); existing preserved"
                )
                seed_warnings.append(
                    f"Seed {entry['collection']}: {len(rejected)} row(s) refused and not "
                    f"merged: " + ", ".join(
                        f"{row['id'] or '?'} ({row['code']})" for row in rejected[:10])
                    + (" ..." if len(rejected) > 10 else "")
                )
            installed_seed.append(
                {
                    **planned,
                    "status": "merged" if added else "skipped",
                    "reason": reason,
                    "added": added,
                    "rejected": rejected,
                    "destination": f"collections/{entry['collection']}/records.tsv",
                }
            )
            continue
        if _seed_meets_locked_checks(entry["collection"], content, base_dir=base):
            # A collection whose schema declares locked_checks does not take
            # its seed as a byte copy: each row is a write the checks decide
            # (a seeded payment against a seeded invoice is checked against
            # it like any other). Same result shape as a fresh copy.
            added, rejected = _merge_seed_rows(
                entry["collection"], content, base_dir=base, package_id=package_id
            )
            if rejected:
                seed_warnings.append(
                    f"Seed {entry['collection']}: {len(rejected)} row(s) refused and not "
                    f"written: " + ", ".join(
                        f"{row['id'] or '?'} ({row['code']})" for row in rejected[:10])
                    + (" ..." if len(rejected) > 10 else "")
                )
            installed_seed.append(
                {
                    **planned,
                    "status": "written",
                    "added": added,
                    "rejected": rejected,
                    "destination": f"collections/{entry['collection']}/records.tsv",
                }
            )
            continue
        if object_replication_journal.is_replicated(entry["collection"]):
            # Replicated: journal first, under the records file lock
            # (object_records.write_seed_file_journalled, replication row 10).
            try:
                landed = object_records.write_seed_file_journalled(
                    entry["collection"], content, base_dir=base, roots=None,
                    actor=f"package-install:{package_id}", write_bytes=_write_file_atomic_bytes,
                )
            except ValueError as exc:
                raise PackageInstallError(f"Package seed is invalid: {entry['path']}: {exc}") from exc
            if not landed:
                raise PackageInstallError(
                    f"Collection {entry['collection']} gained records while the package was "
                    "installing; install it again to merge its seed"
                )
        else:
            _write_file_atomic_bytes(destination, content)
            _attribute_seed_records(entry["collection"], package_id=package_id, base_dir=base)
        written = {
            **planned,
            "status": "written",
            "destination": f"collections/{entry['collection']}/records.tsv",
        }
        # A fresh collection takes the seed file byte for byte (the trusted
        # package-author path; tests/test_package_schema_rules.py checks every
        # shipped seed in CI). The file is not refused here, but two seed rows
        # on one `unique` key are reported, so the install does not claim a
        # clean collection that the next writer will trip over.
        duplicates = _seed_unique_violations(entry["collection"], base_dir=base)
        if duplicates is None:
            seed_warnings.append(
                f"Seed {entry['collection']}: its unique keys could not be checked "
                f"after the seed was written."
            )
        elif duplicates:
            written["unique_violations"] = duplicates
            seed_warnings.append(
                f"Seed {entry['collection']}: {len(duplicates)} unique key(s) held by "
                f"more than one seed row: " + "; ".join(
                    f"{', '.join(v['fields'])} on {', '.join(v['ids'])}"
                    for v in duplicates[:10])
                + (" ..." if len(duplicates) > 10 else "")
            )
        installed_seed.append(written)

    # Seeded rows: refresh the ones an operator never touched, remember what
    # every row looked like, and say what was left alone and why.
    new_seed_baseline: dict[str, dict[str, Any]] = {}
    previous_seed_rows = existing_baseline.get("seed_rows") or {}
    for (entry, _planned, _destination, content), item in zip(seed_writes, installed_seed):
        collection = entry["collection"]
        replaced, kept, rows_baseline = _reconcile_seed_rows(
            collection, content, base_dir=base, package_id=package_id,
            previous=previous_seed_rows.get(collection) or {},
            preexisting=seed_preexisting.get(collection, set()),
        )
        new_seed_baseline.setdefault(collection, {}).update(rows_baseline)
        if replaced:
            item["replaced"] = replaced
            if item.get("status") == "skipped":
                item["status"] = "merged"
            item["reason"] = (
                f"{item.get('reason') or 'seed merged'}; refreshed {len(replaced)} "
                f"row(s) an operator had not edited"
            )
        if kept:
            item["kept"] = kept
            seed_warnings.append(
                f"Seed {collection}: {len(kept)} row(s) differ from this version but were "
                f"left as they are: " + ", ".join(
                    f"{row['id']} ({row['reason']}: {', '.join(row['columns'])})"
                    for row in kept[:10]) + (" ..." if len(kept) > 10 else "")
            )

    # Retire before merging: the rules this package used to ship and no
    # longer does leave the policy first, then this version's are appended.
    # The reverse order would leave a tightened rule in force beside the
    # wide one it replaces between the two writes.
    installed_retractions = _apply_permission_retractions(
        package_id,
        shipped=shipped_rules,
        retracted=retracted_rules,
        baseline=existing_baseline,
        base_dir=base,
    )

    installed_permissions = []
    for planned, rules in permission_writes:
        total, added = _merge_permission_rules(rules, base_dir=base)
        installed_permissions.append(
            {
                **planned,
                "status": "merged",
                "rules": total,
                "new_rules": added,
            }
        )

    # Schedules land last: a task board that points at an object is only
    # honest once that object is on disk.
    installed_schedules = _apply_schedules(
        package["schedules"], plan["schedules"], base_dir=base
    )

    # Nav lands after the seeds, because a package that ships the
    # nav_entries schema itself (app-nav) has to have written it before
    # its own doors can be registered.
    installed_nav = _apply_nav(
        package["nav"], plan["nav"], package_id=package_id, base_dir=base, roots=roots
    )

    # Attention sources land last of all, for the same reason schedules
    # do: a counter that names an object is only honest once that object
    # is on disk, and the row is what the daemon will start executing.
    installed_attention = _apply_attention(
        package["attention"], plan["attention"], package_id=package_id,
        base_dir=base, roots=roots, root=root
    )

    object_package_baselines.record_baseline(
        package_id,
        version=package["version"],
        objects=new_baseline_objects,
        schemas=new_baseline_schemas,
        schema_bodies=new_baseline_schema_bodies,
        # What this version shipped, so the next install can retire what it
        # no longer does (see _permission_retractions).
        permissions=[_rule_baseline_payload(rule) for rule in shipped_rules],
        seed_rows=new_seed_baseline,
        # What this version declared, so installing app-nav later can
        # register it (see _register_installed_declarations).
        nav=package["nav"],
        attention=package["attention"],
        base_dir=base,
    )

    # Install order must not decide whether a package's doors and queues
    # exist. A package installed before app-nav had its `nav` and
    # `attention` reported as `skipped` -- with no warning, and an install
    # that otherwise succeeded -- and nothing ever wrote them afterwards:
    # three separate simulated-organisation runs installed their own package
    # first and got an app with no menu entry and no attention count until
    # somebody reinstalled it. So: an install that provides the registry
    # (ships the nav_entries or attention_sources schema, i.e. app-nav)
    # registers what every already-installed package declared, and an
    # install whose own entries had to be skipped says so in `warnings`.
    provides = {entry["collection"] for entry in package["schemas"]}
    registered_for_others, declaration_warnings = _register_installed_declarations(
        package_id,
        nav=NAV_COLLECTION in provides,
        attention=ATTENTION_COLLECTION in provides,
        root=root,
        base_dir=base,
        roots=roots,
    )
    seed_warnings.extend(declaration_warnings)
    # DRON A6 review (MED-2): a principal-guarded state field that package
    # objects write without asking its guards. A notice, never a refusal.
    import object_governance  # it imports object_records; kept local like the others

    for _entry, _planned, normalized_schema in schema_writes:
        for warning in object_governance.guard_bypass_warnings(normalized_schema, roots):
            seed_warnings.append(f"{warning['message']}: {warning['today']}; {warning['fix']}")
    skipped_nav = [item for item in installed_nav if item.get("status") == "skipped"]
    skipped_attention = [item for item in installed_attention if item.get("status") == "skipped"]
    deferred_attention = [item for item in skipped_attention if item.get("stale_schema_owner")]
    skipped_attention = [item for item in skipped_attention if not item.get("stale_schema_owner")]
    if deferred_attention:
        owner = deferred_attention[0]["stale_schema_owner"]
        seed_warnings.append(
            f"{package_id} declares {len(deferred_attention)} attention source"
            f"{'' if len(deferred_attention) == 1 else 's'} not registered yet: the installed "
            f"{ATTENTION_COLLECTION} schema is older than the one {owner} ships in this tree. "
            f"Installing {owner} registers them; until then this app has no attention count."
        )
    if skipped_nav or skipped_attention:
        seed_warnings.append(
            f"{package_id} declares {len(skipped_nav)} nav entr"
            f"{'y' if len(skipped_nav) == 1 else 'ies'} and {len(skipped_attention)} "
            f"attention source{'' if len(skipped_attention) == 1 else 's'} that were NOT "
            f"registered: app-nav is not installed here ({NAV_COLLECTION} / "
            f"{ATTENTION_COLLECTION} missing). Installing app-nav registers them; until "
            f"then this app has no menu entry and no attention count."
        )

    result = {
        "package": plan["package"],
        "mode": "install",
        "install_enabled": True,
        "allow_replace": allow_replace,
        "safe_to_install": True,
        # The resolved data directory everything below landed in. Reported
        # because "written" is not a claim anybody can check without it --
        # see resolve_base_dir for the afternoon that made this necessary.
        "data_dir": plan["data_dir"],
        "objects": installed_objects,
        "schemas": installed_schemas,
        "permissions": installed_permissions,
        "permission_retractions": installed_retractions,
        "seed": installed_seed,
        "migrations": plan["migrations"],
        "schedules": installed_schedules,
        "nav": installed_nav,
        "attention": installed_attention,
        # Nav entries and attention sources of packages installed BEFORE
        # this one, registered now because this install provided the
        # registry. Each item names the package it belongs to.
        "registered_for_others": registered_for_others,
        "reconciles": reconciles,
        "warnings": seed_warnings,
    }
    if restore_point is not None:
        result["restore_point"] = dict(restore_point)
    return result


def package_status(
    package_id: str,
    *,
    root: Path | str = PACKAGES_DIR,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    object_roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return install/customization status for a package's baselined artifacts."""
    roots = list(object_roots) if object_roots is not None else get_object_roots()
    base = Path(base_dir)

    package = _load_package(package_id, _package_dir(package_id, root))
    summary = _package_summary(package)
    summary["pending_reconciles"] = object_reconciles.count_pending(base_dir=base, package=package_id)

    baseline = object_package_baselines.load_baseline(package_id, base_dir=base)
    if baseline is None:
        summary["installed"] = False
        summary["installed_version"] = None
        summary["customized"] = False
        summary["artifacts"] = []
        return summary

    artifacts: list[dict[str, Any]] = []
    any_customized = False

    for object_id, base_sha in (baseline.get("objects") or {}).items():
        try:
            live = object_source.get_object_source(object_id, roots)
        except (FileNotFoundError, LookupError, OSError, ValueError, object_source.ObjectSourceError):
            state = "removed"
        else:
            state = "pristine" if object_package_baselines.sha256_text(live) == base_sha else "customized"
        if state == "customized":
            any_customized = True
        artifacts.append(
            {
                "kind": "object",
                "id": object_id,
                "state": state,
                "overridden": object_namespace.has_override(object_id),
            }
        )

    for collection, base_sha in (baseline.get("schemas") or {}).items():
        try:
            live = object_schemas.get_schema(collection, base_dir=base, roots=roots)
        except (object_schemas.SchemaNotFoundError, LookupError, OSError, ValueError):
            state = "removed"
        else:
            state = (
                "pristine"
                if object_package_baselines.canonical_schema_hash(live) == base_sha
                else "customized"
            )
        if state == "customized":
            any_customized = True
        artifacts.append({"kind": "schema", "collection": collection, "state": state})

    summary["installed"] = True
    summary["installed_version"] = baseline.get("version")
    summary["customized"] = any_customized
    summary["artifacts"] = artifacts
    return summary


def _package_dir(package_id: str, root: Path | str) -> Path:
    if not validate_package_id(package_id):
        raise InvalidPackageIdError(f"Invalid package id: {package_id}")

    package_dir = Path(root) / package_id
    manifest_path = package_dir / MANIFEST_FILE
    if not package_dir.is_dir() or not manifest_path.is_file():
        raise PackageNotFoundError(f"Package not found: {package_id}")
    return package_dir


def _load_package(package_id: str, package_dir: Path) -> dict[str, Any]:
    manifest_path = package_dir / MANIFEST_FILE
    try:
        payload = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as exc:
        raise InvalidPackageManifestError(f"Package manifest contains invalid JSON: {package_id}") from exc

    return _normalize_manifest(package_id, payload)


def _refuse_unreadable_dron_version(package_id: str, payload: Mapping[str, Any]) -> None:
    """A manifest's `dron` names the DRON it was written for. A later minor
    may add what this server would drop, another major may mean something
    else: either is refused before anything is read, so the author learns
    the cause rather than the first section this server does not know. No
    key means written before versions were declared, and is read as before.
    Only a package declaration is held to this."""
    if "dron" not in payload:
        return
    value = payload["dron"]
    where = f"Package {package_id} {MANIFEST_FILE}"
    match = _DRON_VERSION_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise InvalidPackageManifestError(
            f"{where}: dron {value!r} is not a DRON version; write the version the package "
            f'was written for as "MAJOR.MINOR" text, for example "{DRON_VERSION}" '
            f"(this server reads DRON {DRON_VERSION})"
        )
    asked = (int(match.group(1)), int(match.group(2)))
    major, minor = (int(part) for part in DRON_VERSION.split("."))
    if asked[0] == major and asked[1] <= minor:
        return
    if asked[0] < major:
        remedy = (f"update the package to DRON {major}.x, or install it on a server that reads "
                  f"DRON {value}")
    else:
        remedy = f"upgrade the server to one that reads DRON {value} to install it"
    raise InvalidPackageManifestError(
        f"{where}: the package was written for DRON {value} and this server reads DRON "
        f"{DRON_VERSION}, so it could misread what the package declares; {remedy}. "
        "Nothing was installed."
    )


# What a manifest may say (DRON_VERSION, dron/dron-package.schema.json). Every
# section and entry used to be read key by key and the rest ignored, so a
# misspelt section ("schedule" for "schedules") installed nothing and
# reported success, and a misspelt entry key was a setting never applied.
_MANIFEST_SECTIONS = frozenset({
    "$schema", "dron", "id", "name", "version", "description", "compatibility", "dependencies",
    "objects", "schemas", "permissions", "seed", "migrations", "connectors", "schedules",
    "nav", "nav_optional", "attention",
})
_MANIFEST_ENTRY_KEYS = {
    "dependencies": frozenset({"id", "version"}),
    "objects": frozenset({"id", "path"}),
    "schemas": frozenset({"collection", "path"}),
    "permissions": frozenset({"path"}),
    "seed": frozenset({"collection", "path"}),
    "migrations": frozenset({"id", "path"}),
    "connectors": frozenset({"collection", "module", "entry"}),
    "schedules": frozenset({"id", "object_id", "schedule", "type", "method", "payload", "description"}),
    "nav": frozenset({"id", "label", "path", "blurb", "surface", "group", "order"}),
    "attention": frozenset({
        "id", "label", "path", "collection", "where", "detail", "object_id", "reads",
        "nav_id", "group", "severity",
    }),
}


def _refuse_unknown_manifest_keys(package_id: str, payload: Mapping[str, Any]) -> None:
    for key in payload:
        if key not in _MANIFEST_SECTIONS:
            raise InvalidPackageManifestError(
                f"Package {package_id} {MANIFEST_FILE}: unknown section {key!r}"
                f"{object_permissions.did_you_mean(str(key), _MANIFEST_SECTIONS)}"
            )
    for section, allowed in _MANIFEST_ENTRY_KEYS.items():
        entries = payload.get(section)
        if not isinstance(entries, list):
            continue  # the section's own normalizer refuses it
        for number, entry in enumerate(entries, start=1):
            if not isinstance(entry, Mapping):
                continue
            for key in entry:
                if key not in allowed:
                    raise InvalidPackageManifestError(
                        f"Package {package_id} {MANIFEST_FILE} {section} entry {number}: "
                        f"unknown key {key!r}{object_permissions.did_you_mean(str(key), allowed)}"
                    )


_MANIFEST_LIST_SECTIONS = (
    "dependencies", "objects", "schemas", "permissions", "seed", "migrations", "connectors",
    "schedules", "nav", "attention",
)
_ATTENTION_OPERATORS = ("eq", "ne", "in", "gte", "lte", "gt", "lt", "older_than_days")
_CONNECTOR_ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _refuse_loose_manifest_values(package_id: str, payload: Mapping[str, Any]) -> None:
    """Refuse what dron/dron-package.schema.json refuses and the normalizers
    below used to read as absent or as a default: a null section, a value
    of the wrong kind for an optional key, a blank where a choice is
    required. Install and dry run only; a manifest already installed is
    not read through here."""
    def refuse(where: str, message: str) -> None:
        raise InvalidPackageManifestError(f"Package {package_id} {MANIFEST_FILE}{where}: {message}")

    def check_text(where: str, mapping: Mapping[str, Any], key: str, *, blank_ok: bool) -> None:
        if key not in mapping:
            return
        value = mapping[key]
        if not isinstance(value, str):
            refuse(where, f"{key} must be text, not {value!r} (leave the key out to say nothing)")
        if not blank_ok and not value.strip():
            refuse(where, f"{key} must not be blank (leave the key out to say nothing)")

    for section in _MANIFEST_LIST_SECTIONS:
        if section in payload and payload[section] is None:
            refuse("", f"{section} must be a list, not null (leave the section out, or write [])")
    if "description" in payload and not isinstance(payload["description"], str):
        refuse("", f"description must be text, not {payload['description']!r} (leave the key out to say nothing)")
    compatibility = payload.get("compatibility", {})
    if compatibility is None:
        refuse("", "compatibility must be an object, not null (leave the key out, or write {})")
    if isinstance(compatibility, Mapping):
        for key, value in compatibility.items():
            if not isinstance(value, str):
                refuse("", f"compatibility {key!r} must be text such as '>=0.1', not {value!r}")

    def entries(section: str):
        value = payload.get(section)
        if isinstance(value, list):
            for number, entry in enumerate(value, start=1):
                if isinstance(entry, Mapping):
                    yield f" {section} entry {number}", entry

    for where, entry in entries("schedules"):
        check_text(where, entry, "description", blank_ok=True)
    for where, entry in entries("connectors"):
        if "entry" in entry:
            check_text(where, entry, "entry", blank_ok=False)
            if not _CONNECTOR_ENTRY_RE.fullmatch(entry["entry"]):
                refuse(where, f"entry {entry['entry']!r} must be a function name: letters, digits and "
                              "underscores, not starting with a digit")
    for where, entry in entries("nav"):
        check_text(where, entry, "blurb", blank_ok=True)
        check_text(where, entry, "group", blank_ok=True)
        if "order" in entry and (entry["order"] is None or entry["order"] == ""):
            refuse(where, f"order must be a whole number such as 10, not {entry['order']!r} "
                          "(leave the key out for the default)")
        if "surface" in entry:
            check_text(where, entry, "surface", blank_ok=False)
    for where, entry in entries("attention"):
        check_text(where, entry, "group", blank_ok=True)
        check_text(where, entry, "nav_id", blank_ok=False)
        if "severity" in entry:
            check_text(where, entry, "severity", blank_ok=False)
            if entry["severity"] != entry["severity"].strip() or (
                    entry["severity"].lower() in _ATTENTION_SEVERITIES
                    and entry["severity"] not in _ATTENTION_SEVERITIES):
                refuse(where, f"severity {entry['severity']!r} is not DRON; write one of "
                              f"{', '.join(_ATTENTION_SEVERITIES)}")
        if "reads" in entry and not isinstance(entry["reads"], list):
            refuse(where, f"reads must be a list of collection names, not {entry['reads']!r} "
                          "(leave the key out, or write [])")
        _refuse_loose_attention_filters(where, entry, refuse, check_text)


def _refuse_loose_attention_filters(where: str, entry: Mapping[str, Any], refuse, check_text) -> None:
    def operators(label: str, where_clause: Any) -> None:
        if not isinstance(where_clause, Mapping):
            return  # object_attention refuses it, with its own message
        for field, expected in where_clause.items():
            for condition in expected if isinstance(expected, list) else [expected]:
                if not isinstance(condition, Mapping):
                    continue
                op = condition.get("op")
                if not isinstance(op, str) or op not in _ATTENTION_OPERATORS:
                    if isinstance(op, str) and op.strip().lower() in _ATTENTION_OPERATORS:
                        hint = f"; write {op.strip().lower()!r}"
                    else:
                        hint = f"; write one of {', '.join(_ATTENTION_OPERATORS)}"
                    refuse(where, f"{label} {field}: op {op!r} is not DRON{hint}"
                                  if "op" in condition else
                                  f"{label} {field}: a condition needs an op, one of "
                                  f"{', '.join(_ATTENTION_OPERATORS)}")

    if "where" in entry:
        operators("where", entry["where"])
    if "detail" in entry:
        detail = entry["detail"]
        if detail is None or detail in ("", [], {}):
            refuse(where, f"detail must be a part or a list of parts, not {detail!r} "
                          "(leave the key out for no detail)")
        for number, part in enumerate(detail if isinstance(detail, list) else [detail], start=1):
            if not isinstance(part, Mapping):
                continue  # object_attention refuses it, with its own message
            label = f"detail part {number}"
            if "op" in part and not isinstance(part["op"], str):
                refuse(where, f"{label}: op must be text, one of count, sum, max_age_days, not {part['op']!r}")
            if "format" in part:
                fmt = part["format"]
                if not isinstance(fmt, str) or not fmt.strip():
                    refuse(where, f"{label}: format must be one of integer, cents, dollars, hours, "
                                  f"not {fmt!r} (leave the key out for integer)")
            if "where" in part:
                operators(f"{label} where", part["where"])


def _declared_flag(payload: Mapping[str, Any], key: str, *, package_id: str) -> bool:
    """A manifest true/false. bool("no") is True, so text is refused, not read."""
    value = payload.get(key, False)
    if not isinstance(value, bool):
        raise InvalidPackageManifestError(
            f"Package {package_id} {MANIFEST_FILE}: {key} must be true or false, not {value!r}"
        )
    return value


def _declared_text(payload: Mapping[str, Any], key: str, *, package_id: str) -> str | None:
    """Optional manifest text. Anything else used to become nothing without a word."""
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise InvalidPackageManifestError(
            f"Package {package_id} {MANIFEST_FILE}: {key} must be text, not {value!r}"
        )
    return value


def _refuse_other_spelling(
    mapping: Mapping[str, Any], key: str, choices: Iterable[str], *, where: str
) -> None:
    """DRON spells a choice one way. The loader used to change the case of
    whatever it was given ("CRON", "Public"); now that is refused, with the
    spelling, so the file says what the server reads. Anything that is not a
    case variant is left to the caller's own check and message."""
    value = mapping.get(key)
    if not isinstance(value, str) or value in choices:
        return
    for choice in choices:
        if value.strip().lower() == choice.lower():
            raise InvalidPackageManifestError(
                f"Package {where}: {key} {value!r} is not DRON; write {choice!r}"
            )


def _normalize_manifest(package_id: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise InvalidPackageManifestError(f"Package manifest must contain an object: {package_id}")
    _refuse_unreadable_dron_version(package_id, payload)
    _refuse_unknown_manifest_keys(package_id, payload)
    _refuse_loose_manifest_values(package_id, payload)

    manifest_id = _required_text(payload, "id", package_id=package_id)
    if manifest_id != package_id:
        raise InvalidPackageManifestError(
            f"Package manifest id does not match directory: {package_id}"
        )
    if not validate_package_id(manifest_id):
        raise InvalidPackageIdError(f"Invalid package id: {manifest_id}")

    version = _required_text(payload, "version", package_id=package_id)
    if not _VERSION_RE.fullmatch(version):
        raise InvalidPackageManifestError(f"Invalid package version: {package_id}")

    return {
        "id": manifest_id,
        "name": _required_text(payload, "name", package_id=package_id),
        "version": version,
        "description": _optional_text(_declared_text(payload, "description", package_id=package_id)),
        "compatibility": _mapping_field(payload.get("compatibility"), package_id=package_id),
        "dependencies": _normalize_dependencies(payload.get("dependencies", []), package_id=package_id),
        "objects": _normalize_objects(payload.get("objects", []), package_id=package_id),
        "schemas": _normalize_collection_paths(
            payload.get("schemas", []),
            package_id=package_id,
            collection_key="collection",
            section="schemas",
        ),
        "permissions": _normalize_path_entries(
            payload.get("permissions", []),
            package_id=package_id,
            section="permissions",
        ),
        "seed": _normalize_collection_paths(
            payload.get("seed", []),
            package_id=package_id,
            collection_key="collection",
            section="seed",
        ),
        "migrations": _normalize_migrations(payload.get("migrations", []), package_id=package_id),
        "connectors": _normalize_connectors(payload.get("connectors", []), package_id=package_id),
        "schedules": _normalize_schedules(payload.get("schedules", []), package_id=package_id),
        "nav": _normalize_nav(payload.get("nav", []), package_id=package_id),
        "attention": _normalize_attention(payload.get("attention", []), package_id=package_id),
        # The documented opt-out for a package that ships a site_* object
        # which is not a door: a JS widget (site_thread), a fragment
        # (site_materialize_run_button), or a per-record document reached
        # from the record itself (site_packing_slip). Saying so in the
        # manifest is the point -- "this app has no front page" becomes a
        # reviewable claim rather than an omission nobody notices.
        "nav_optional": _declared_flag(payload, "nav_optional", package_id=package_id),
    }


def _package_summary(package: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": package["id"],
        "name": package["name"],
        "version": package["version"],
        "description": package.get("description"),
        "status": "available",
        "object_count": len(package["objects"]),
        "schema_count": len(package["schemas"]),
        "permission_count": len(package["permissions"]),
        "seed_count": len(package["seed"]),
        "migration_count": len(package["migrations"]),
        "dependency_count": len(package["dependencies"]),
        "connector_count": len(package.get("connectors", [])),
        "schedule_count": len(package.get("schedules", [])),
        "nav_count": len(package.get("nav", [])),
        "attention_count": len(package.get("attention", [])),
    }


def _normalize_objects(payload: Any, *, package_id: str) -> list[dict[str, str]]:
    entries = _list_field(payload, package_id=package_id, section="objects")
    normalized = []
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="objects")
        object_id = _required_text(mapping, "id", package_id=package_id)
        if not validate_object_id(object_id):
            raise InvalidPackageManifestError(f"Invalid package object id: {object_id}")
        normalized.append(
            {
                "id": object_id,
                "path": _safe_relative_path(
                    _required_text(mapping, "path", package_id=package_id),
                    package_id=package_id,
                    section="objects",
                ),
            }
        )
    return normalized


def _normalize_collection_paths(
    payload: Any,
    *,
    package_id: str,
    collection_key: str,
    section: str,
) -> list[dict[str, str]]:
    entries = _list_field(payload, package_id=package_id, section=section)
    normalized = []
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section=section)
        collection = _required_text(mapping, collection_key, package_id=package_id)
        if not object_collections.validate_collection_name(collection):
            raise InvalidPackageManifestError(f"Invalid package collection: {collection}")
        normalized.append(
            {
                collection_key: collection,
                "path": _safe_relative_path(
                    _required_text(mapping, "path", package_id=package_id),
                    package_id=package_id,
                    section=section,
                ),
            }
        )
    return normalized


def _normalize_path_entries(
    payload: Any,
    *,
    package_id: str,
    section: str,
) -> list[dict[str, str]]:
    entries = _list_field(payload, package_id=package_id, section=section)
    normalized = []
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section=section)
        normalized.append(
            {
                "path": _safe_relative_path(
                    _required_text(mapping, "path", package_id=package_id),
                    package_id=package_id,
                    section=section,
                )
            }
        )
    return normalized


def _normalize_migrations(payload: Any, *, package_id: str) -> list[dict[str, str]]:
    entries = _list_field(payload, package_id=package_id, section="migrations")
    normalized = []
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="migrations")
        migration_id = _required_text(mapping, "id", package_id=package_id)
        if not _MIGRATION_ID_RE.fullmatch(migration_id):
            raise InvalidPackageManifestError(f"Invalid package migration id: {migration_id}")
        normalized.append(
            {
                "id": migration_id,
                "path": _safe_relative_path(
                    _required_text(mapping, "path", package_id=package_id),
                    package_id=package_id,
                    section="migrations",
                ),
            }
        )
    return normalized


def _normalize_connectors(payload: Any, *, package_id: str) -> list[dict[str, str]]:
    """A `connectors` entry declares that a collection is reconciled against an
    external system by a connector module inside this package (see
    object_connectors / plan/vocabulary/03-external-connectors-spec.md):
    `{collection, module, entry?}`. `module` is validated as a package-relative
    path (escape-checked again at load time); `entry` defaults to `reconcile`."""
    entries = _list_field(payload, package_id=package_id, section="connectors")
    normalized = []
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="connectors")
        collection = _required_text(mapping, "collection", package_id=package_id)
        if not object_collections.validate_collection_name(collection):
            raise InvalidPackageManifestError(f"Invalid package connector collection: {collection}")
        module = _safe_relative_path(
            _required_text(mapping, "module", package_id=package_id),
            package_id=package_id,
            section="connectors",
        )
        entry_name = _optional_text(mapping.get("entry")) or "reconcile"
        if not entry_name.isidentifier():
            raise InvalidPackageManifestError(f"Invalid connector entry: {entry_name}")
        normalized.append({"collection": collection, "module": module, "entry": entry_name})
    return normalized


def _normalize_schedules(payload: Any, *, package_id: str) -> list[dict[str, Any]]:
    """A `schedules` entry declares a recurring pass the app needs to work:
    `{id, object_id, schedule, type?, method?, payload?, description?}`.

    Time-driven work belongs to the daemon (docs/logic-decisions.md #2),
    and until now the declaration of WHICH work lived only in a running
    server's state. That made a schedule invisible to review, absent from
    a fresh install, and lost on a rebuild. Declaring it here makes the
    recurring pass part of the package, like the object it calls.

    The id becomes a `task_<id>` state key, so it is restricted to the
    characters a key can safely hold; every other field is validated here
    rather than at 3am inside the daemon, where a bad cron string is a
    pass that quietly does nothing.
    """
    entries = _list_field(payload, package_id=package_id, section="schedules")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="schedules")
        schedule_id = _required_text(mapping, "id", package_id=package_id)
        if not _SCHEDULE_ID_RE.fullmatch(schedule_id):
            raise InvalidPackageManifestError(f"Invalid package schedule id: {schedule_id}")
        if schedule_id in seen:
            raise InvalidPackageManifestError(
                f"Duplicate package schedule id: {schedule_id}"
            )
        seen.add(schedule_id)

        object_id = _required_text(mapping, "object_id", package_id=package_id)
        if not validate_object_id(object_id):
            raise InvalidPackageManifestError(
                f"Invalid package schedule object_id: {object_id}"
            )

        _refuse_other_spelling(mapping, "type", _SCHEDULE_TYPES, where=f"schedule {schedule_id}")
        schedule_type = (_optional_text(mapping.get("type")) or "cron").lower()
        if schedule_type not in _SCHEDULE_TYPES:
            raise InvalidPackageManifestError(
                f"Package schedule type must be cron|onetime: {schedule_id}"
            )

        expression = _required_text(mapping, "schedule", package_id=package_id)
        _validate_schedule_expression(expression, schedule_type, schedule_id=schedule_id)

        _refuse_other_spelling(mapping, "method", _SCHEDULE_METHODS, where=f"schedule {schedule_id}")
        method = (_optional_text(mapping.get("method")) or "POST").upper()
        if method not in _SCHEDULE_METHODS:
            raise InvalidPackageManifestError(
                f"Invalid package schedule method: {schedule_id}"
            )

        task_payload = mapping.get("payload", {})
        if task_payload in (None, ""):
            task_payload = {}
        if not isinstance(task_payload, Mapping):
            raise InvalidPackageManifestError(
                f"Package schedule payload must be an object: {schedule_id}"
            )

        normalized.append({
            "id": schedule_id,
            "object_id": object_id,
            "method": method,
            "payload": dict(task_payload),
            "schedule": expression,
            "type": schedule_type,
            "description": _optional_text(mapping.get("description")),
        })
    return normalized


def _validate_schedule_expression(
    expression: str,
    schedule_type: str,
    *,
    schedule_id: str,
) -> None:
    """Reject a schedule that could never fire, at install time.

    The daemon treats an unparseable expression as "no next run" and moves
    on in silence, so a typo here is a pass that never runs and never
    complains -- the failure this whole feature exists to end. Cron is
    checked with croniter where it is installed, and structurally where it
    is not, so validation degrades rather than disappearing.
    """
    if "\t" in expression or "\n" in expression:
        raise InvalidPackageManifestError(
            f"Package schedule expression may not contain tabs or newlines: {schedule_id}"
        )
    if schedule_type == "onetime":
        from datetime import datetime

        try:
            datetime.fromisoformat(expression.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidPackageManifestError(
                f"Package onetime schedule must be an ISO timestamp: {schedule_id}"
            ) from exc
        return

    try:
        from croniter import croniter
    except ImportError:
        croniter = None
    if croniter is not None:
        if not croniter.is_valid(expression):
            raise InvalidPackageManifestError(
                f"Invalid package cron expression: {schedule_id}"
            )
        return
    if len(expression.split()) not in (5, 6):
        raise InvalidPackageManifestError(
            f"Package cron expression must have 5 or 6 fields: {schedule_id}"
        )


def _load_scheduler_tasks(base_dir: Path) -> dict[str, dict[str, Any]]:
    """Every task currently on the daemon's board, keyed by schedule id.

    Unreadable rows are skipped rather than raising: one hand-edited task
    must not make a package uninstallable.
    """
    try:
        state = object_state.get_object_state(SCHEDULER_OBJECT_ID, base_dir=base_dir)
    except Exception:
        return {}
    tasks: dict[str, dict[str, Any]] = {}
    for key, value in state.items():
        if not str(key).startswith(_TASK_KEY_PREFIX):
            continue
        try:
            task = json.loads(value)
        except (TypeError, ValueError):
            continue
        if isinstance(task, Mapping):
            tasks[str(key)[len(_TASK_KEY_PREFIX):]] = dict(task)
    return tasks


def _schedule_change(
    entry: Mapping[str, Any],
    *,
    existing: Mapping[str, dict[str, Any]],
    installable_object_ids: set[str],
    warnings: list[str],
) -> dict[str, Any]:
    live = existing.get(entry["id"])
    if live is None:
        action = "create"
    elif all(live.get(field) == entry[field]
             for field in ("object_id", "method", "payload", "schedule", "type")) \
            and (live.get("description") or None) == entry["description"]:
        # The description is compared too, so a plan that says "unchanged"
        # is one where nothing at all is about to be written -- a dry run
        # that under-reports is worse than no dry run.
        action = "unchanged"
    else:
        action = "update"

    if entry["object_id"] not in installable_object_ids:
        # A schedule aimed at an object that will not exist is the silent
        # failure this feature exists to end, so it blocks the install
        # rather than landing as a task that can never run.
        warnings.append(
            f"Schedule {entry['id']} targets an object this install will not "
            f"provide: {entry['object_id']}"
        )

    change = {
        "id": entry["id"],
        "object_id": entry["object_id"],
        "schedule": entry["schedule"],
        "type": entry["type"],
        "exists": live is not None,
        "action": action,
    }
    if live is not None:
        change["status"] = live.get("status", "active")
        change["run_count"] = live.get("run_count", 0)
    return change


def _apply_schedules(
    schedules: Iterable[Mapping[str, Any]],
    planned: Iterable[Mapping[str, Any]],
    *,
    base_dir: Path,
) -> list[dict[str, Any]]:
    """Write the package's schedules onto the daemon's task board.

    Two things are deliberately preserved across an install:

    **Run history** -- last_run/run_count/next_run belong to the daemon,
    not the package. Resetting them on an upgrade would make an operator's
    "when did this last work?" unanswerable.

    **A pause** -- if someone paused a task, it stays paused. The package
    declares what SHOULD run; an operator decides what DOES right now, and
    a reinstall that silently restarts a deliberately-stopped nightly pass
    is how an upgrade becomes an incident.

    A changed expression clears next_run so the daemon recomputes it from
    the new one; an unchanged expression keeps the pending firing exactly
    where it was, so reinstalling an app does not skip tonight's run.
    """
    entries = list(schedules)
    plans = list(planned)
    if not entries:
        return []

    manager = object_state.ObjectStateManager(SCHEDULER_OBJECT_ID, base_dir=base_dir)
    applied = []
    for entry, plan in zip(entries, plans, strict=True):
        key = f"{_TASK_KEY_PREFIX}{entry['id']}"
        raw = manager.get(key)
        live: dict[str, Any] = {}
        if raw is not None:
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, Mapping):
                live = dict(parsed)

        task = {
            "id": entry["id"],
            "object_id": entry["object_id"],
            "method": entry["method"],
            "payload": entry["payload"],
            "schedule": entry["schedule"],
            "type": entry["type"],
            "status": live.get("status", "active"),
        }
        if entry.get("description"):
            task["description"] = entry["description"]
        for field in _SCHEDULE_RUNTIME_FIELDS:
            if field in live:
                task[field] = live[field]
        if live and live.get("schedule") != entry["schedule"]:
            task["next_run"] = None

        if live and json.dumps(live, sort_keys=True) == json.dumps(task, sort_keys=True):
            status = "unchanged"
        else:
            manager.set(key, json.dumps(task))
            status = "updated" if live else "written"

        applied.append({**plan, "status": status, "task_status": task["status"],
                        "destination": f"state/{SCHEDULER_OBJECT_ID}/{key}"})
    return applied


def _normalize_nav(payload: Any, *, package_id: str) -> list[dict[str, Any]]:
    """A `nav` entry declares a door the app puts on the site:
    `{id, label, path, blurb?, surface?, group?, order?}`.

    Navigation used to be a hand-maintained list, and there were three of
    them -- the app switcher's JS array, the home page's tile list, and
    the search result URL map -- each edited by whoever remembered. They
    disagreed by four entries and between them knew about none of the
    eight newest apps, so the front door of the server advertised a
    server that no longer existed. A menu built by hand rots the moment
    somebody ships without editing it; a menu FOLDED over what every
    installed package declares cannot.

    The id becomes the `nav_entries` record id, so it is restricted to
    the characters a record id can safely hold. `path` is validated for
    shape only -- whether anything answers it is a routing question this
    module deliberately does not pretend to answer (see `_nav_change`).
    """
    entries = _list_field(payload, package_id=package_id, section="nav")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="nav")
        nav_id = _required_text(mapping, "id", package_id=package_id)
        if not _NAV_ID_RE.fullmatch(nav_id):
            raise InvalidPackageManifestError(f"Invalid package nav id: {nav_id}")
        if nav_id in seen:
            raise InvalidPackageManifestError(f"Duplicate package nav id: {nav_id}")
        seen.add(nav_id)

        label = _required_text(mapping, "label", package_id=package_id)
        path = _required_text(mapping, "path", package_id=package_id)
        if not path.startswith("/"):
            raise InvalidPackageManifestError(
                f"Package nav path must start with '/': {nav_id}"
            )
        if any(character.isspace() for character in path):
            # A path with a space or a newline in it is a link that never
            # resolves and a TSV cell that can break the row it lives in.
            raise InvalidPackageManifestError(
                f"Package nav path may not contain whitespace: {nav_id}"
            )

        _refuse_other_spelling(mapping, "surface", _NAV_SURFACES, where=f"nav {nav_id}")
        surface = (_optional_text(mapping.get("surface")) or "member").lower()
        if surface not in _NAV_SURFACES:
            raise InvalidPackageManifestError(
                f"Package nav surface must be public|member|operator|hidden: {nav_id}"
            )

        order = mapping.get("order", _NAV_DEFAULT_ORDER)
        if order in (None, ""):
            order = _NAV_DEFAULT_ORDER
        if isinstance(order, bool) or not isinstance(order, int):
            raise InvalidPackageManifestError(
                f"Package nav order must be an integer: {nav_id}"
            )

        normalized.append({
            "id": nav_id,
            "label": label,
            "path": path,
            "blurb": _optional_text(mapping.get("blurb")) or "",
            "group": _optional_text(mapping.get("group")) or _NAV_DEFAULT_GROUP,
            "surface": surface,
            "order": order,
        })
    return normalized


def _load_nav_entries(
    base_dir: Path,
    *,
    roots: Iterable[Path] | None = None,
) -> dict[str, dict[str, str]] | None:
    """Every nav entry currently registered, keyed by record id.

    ``None`` means the `nav_entries` collection is not installed at all
    (app-nav absent). That is not an error: a package must never fail to
    install because the navigation app is missing, any more than an app
    should fail because nobody has opened the menu yet.
    """
    try:
        rows = object_records.read_collection_records(
            NAV_COLLECTION, base_dir=base_dir, roots=roots)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return None
    except (OSError, ValueError):
        # A hand-edited row must not make a package uninstallable, the
        # same posture _load_scheduler_tasks takes.
        return {}
    return {str(row.get("id") or ""): dict(row) for row in rows if row.get("id")}


def _nav_change(
    entry: Mapping[str, Any],
    *,
    existing: Mapping[str, Mapping[str, str]],
    package_id: str,
    warnings: list[str],
) -> dict[str, Any]:
    live = existing.get(entry["id"])
    if live is None:
        action = "create"
    elif all(str(live.get(field) or "") == str(entry[field]) for field in _NAV_PACKAGE_FIELDS):
        # Every package-owned field is compared, blurb and order
        # included, so a plan that says "unchanged" is one where nothing
        # at all is about to be written -- a dry run that under-reports
        # is worse than no dry run.
        action = "unchanged"
    else:
        action = "update"

    # Whether a path is actually SERVED is not knowable here: routing has
    # three sources (convention, site_routes records, views records) and
    # two of them are data this install may be about to seed. Guessing
    # would produce false blockers, so the only thing refused is the one
    # collision that is unambiguous and destructive: two packages fighting
    # over one door, where whichever installs last silently wins.
    owner = str((live or {}).get("package") or "")
    if owner and owner != package_id:
        warnings.append(
            f"Nav entry {entry['id']} is already registered by another package: {owner}"
        )
    for other_id, other in existing.items():
        if other_id == entry["id"]:
            continue
        other_owner = str(other.get("package") or "")
        if other_owner and other_owner != package_id and other.get("path") == entry["path"]:
            warnings.append(
                f"Nav entry {entry['id']} claims a path already registered by "
                f"{other_owner}: {entry['path']}"
            )

    return {
        "id": entry["id"],
        "label": entry["label"],
        "path": entry["path"],
        "group": entry["group"],
        "surface": entry["surface"],
        "exists": live is not None,
        "action": action,
    }


def _apply_nav(
    nav: Iterable[Mapping[str, Any]],
    planned: Iterable[Mapping[str, Any]],
    *,
    package_id: str,
    base_dir: Path,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """Register the package's doors in the `nav_entries` collection.

    Two things are deliberately preserved across an install:

    **The operator's `hidden`** -- `operator_hidden` is the one column an
    install never writes on an existing row. The package declares what
    the app IS; the operator decides what they want to SEE, and an
    upgrade that silently un-hides a page somebody deliberately took off
    the menu is the same class of incident as one that restarts a paused
    nightly pass.

    **Somebody else's row** -- entries this package did not register are
    not touched and not deleted. Removing a `nav` entry from a manifest
    leaves the row alone, matching the rest of install: deregistering
    never destroys.

    A missing `nav_entries` collection is reported and skipped rather
    than raised. The nav app is not a dependency of being installable.
    """
    entries = list(nav)
    plans = list(planned)
    if not entries:
        return []

    existing = _load_nav_entries(base_dir, roots=roots)
    if existing is None:
        return [
            {**plan, "status": "skipped",
             "reason": f"{NAV_COLLECTION} collection is not installed"}
            for plan in plans
        ]

    applied = []
    for entry, plan in zip(entries, plans, strict=True):
        live = existing.get(entry["id"])
        row = {
            "package": package_id,
            "label": entry["label"],
            "path": entry["path"],
            "blurb": entry["blurb"],
            "group": entry["group"],
            "surface": entry["surface"],
            "order": str(entry["order"]),
        }
        if live is None:
            object_records.create_collection_record(
                NAV_COLLECTION,
                {"id": entry["id"], "operator_hidden": "false", **row},
                base_dir=base_dir, roots=roots, actor=f"package:{package_id}",
            )
            status = "written"
        elif all(str(live.get(field) or "") == row[field] for field in row):
            status = "unchanged"
        else:
            # `row` carries no operator_hidden key at all, so the update
            # cannot reach that column even by accident.
            object_records.update_collection_record(
                NAV_COLLECTION, entry["id"], row,
                base_dir=base_dir, roots=roots, actor=f"package:{package_id}",
            )
            status = "updated"

        applied.append({**plan, "status": status,
                        "destination": f"collections/{NAV_COLLECTION}/{entry['id']}"})
    return applied


def _normalize_attention(payload: Any, *, package_id: str) -> list[dict[str, Any]]:
    """An `attention` entry declares one queue of things that need a human:
    `{id, object_id, label, path, nav_id?, group?, severity?}`.

    Every gate and derived state on this server ends in a pile somebody
    has to look at -- receipts waiting to be confirmed into expenses, time
    entries waiting for an approver, invoices past their due date, bank
    lines nothing matched. The system computes those piles constantly and
    then discards them: `system_scan_processor` returns a field called
    `needing_a_human` that no surface has ever read. What was missing was
    not the arithmetic, it was a place to declare that the arithmetic
    MEANS something -- and the only honest place for that definition is
    the package that owns the domain, because nobody else knows that
    `extracted` is a waiting room and `confirmed` is not.

    `object_id` names the provider, an object exposing `COUNT(request) ->
    {"count": int, "detail"?: str}`, with `reads` naming the collections it
    folds (its number reaches only viewers who may read every row of them;
    without it, only admins). Or, instead of `object_id`, the entry
    declares the count -- `collection`, `where`, optional `detail` -- and
    object_attention counts it for each viewer, through the permission
    engine; that is the form for "rows of one collection in a waiting
    state", which ten providers were. `path` is validated for shape only,
    exactly as `nav` paths are: whether anything answers it is a routing
    question this module deliberately does not pretend to answer.
    `nav_id` is the door this count decorates, so the app list can read
    "Invoices - 5 overdue" without a second surface to maintain; it is
    optional because a queue can belong to a package that ships no page
    at all (app-intake is one).
    """
    entries = _list_field(payload, package_id=package_id, section="attention")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        mapping = _entry_mapping(entry, package_id=package_id, section="attention")
        attention_id = _required_text(mapping, "id", package_id=package_id)
        if not _ATTENTION_ID_RE.fullmatch(attention_id):
            raise InvalidPackageManifestError(
                f"Invalid package attention id: {attention_id}")
        if attention_id in seen:
            raise InvalidPackageManifestError(
                f"Duplicate package attention id: {attention_id}")
        seen.add(attention_id)

        declared = _normalize_attention_declaration(mapping, attention_id)
        if declared is None:
            object_id = _required_text(mapping, "object_id", package_id=package_id)
            if not validate_object_id(object_id):
                raise InvalidPackageManifestError(
                    f"Invalid package attention object_id: {object_id}")
            # `reads`: the collections the provider folds its number from.
            # The number is computed with no viewer, so it is shown only to
            # a viewer who may read every row of each (object_attention.
            # provider_shown_to); without it, only to admins.
            try:
                reads = object_attention.parse_reads(mapping.get("reads"))
            except object_attention.InvalidDeclarationError as exc:
                raise InvalidPackageManifestError(
                    f"Package attention {attention_id}: {exc}") from exc
            declared = {"object_id": object_id, "collection": "", "where": "", "detail": "",
                        "reads": object_attention.canonical_json(reads)}
        elif "reads" in mapping:
            raise InvalidPackageManifestError(
                f"Package attention {attention_id}: a declared count is counted for each "
                "viewer over the rows they may read; reads is for a provider (object_id)")

        label = _required_text(mapping, "label", package_id=package_id)
        path = _required_text(mapping, "path", package_id=package_id)
        if not path.startswith("/"):
            raise InvalidPackageManifestError(
                f"Package attention path must start with '/': {attention_id}"
            )
        if any(character.isspace() for character in path):
            # A count nobody can click is a number on a poster. A path
            # with a space or a newline in it is both a link that never
            # resolves and a TSV cell that can break the row it lives in.
            raise InvalidPackageManifestError(
                f"Package attention path may not contain whitespace: {attention_id}"
            )

        nav_id = _optional_text(mapping.get("nav_id")) or ""
        if nav_id and not _NAV_ID_RE.fullmatch(nav_id):
            raise InvalidPackageManifestError(
                f"Invalid package attention nav_id: {attention_id}")

        severity = (_optional_text(mapping.get("severity"))
                    or _ATTENTION_DEFAULT_SEVERITY).lower()
        if severity not in _ATTENTION_SEVERITIES:
            raise InvalidPackageManifestError(
                f"Package attention severity must be normal|warning|urgent: {attention_id}"
            )

        normalized.append({
            "id": attention_id,
            **declared,
            "label": label,
            "path": path,
            "nav_id": nav_id,
            "group": _optional_text(mapping.get("group")) or _ATTENTION_DEFAULT_GROUP,
            "severity": severity,
        })
    return normalized


def _normalize_attention_declaration(
    mapping: Mapping[str, Any], attention_id: str,
) -> dict[str, str] | None:
    """The `collection` + `where` (+ `detail`) form of an attention entry,
    validated and stored as canonical JSON text; None for a provider entry.

    Exactly one of `object_id` and `collection`: an entry naming both
    would have two definitions of one number, and whichever the daemon or
    the page happened to prefer would silently win. The vocabulary and its
    reasons are object_attention's.
    """
    collection = _optional_text(mapping.get("collection"))
    if not collection:
        for key in ("where", "detail"):
            if key in mapping:
                raise InvalidPackageManifestError(
                    f"Package attention {key} needs a collection: {attention_id}")
        return None
    if _optional_text(mapping.get("object_id")):
        raise InvalidPackageManifestError(
            f"Package attention names both object_id and collection: {attention_id}")
    if not _ATTENTION_COLLECTION_RE.fullmatch(collection):
        raise InvalidPackageManifestError(
            f"Invalid package attention collection: {attention_id}")
    try:
        where = object_attention.parse_where(mapping.get("where"))
        detail = object_attention.parse_detail(mapping.get("detail"))
    except object_attention.InvalidDeclarationError as exc:
        raise InvalidPackageManifestError(
            f"Package attention {attention_id}: {exc}") from exc
    return {
        "object_id": "",
        "collection": collection,
        "where": object_attention.canonical_json(where),
        "detail": object_attention.canonical_json(detail),
        "reads": "",
    }


def _load_attention_sources(
    base_dir: Path,
    *,
    roots: Iterable[Path] | None = None,
) -> dict[str, dict[str, str]] | None:
    """Every attention source currently registered, keyed by record id.

    ``None`` means the `attention_sources` collection is not installed at
    all (app-nav absent). Same posture as `_load_nav_entries`: a package
    must never fail to install because the home screen is missing, any
    more than an app should fail because nobody has looked at it yet.
    """
    try:
        rows = object_records.read_collection_records(
            ATTENTION_COLLECTION, base_dir=base_dir, roots=roots)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return None
    except (OSError, ValueError):
        # A hand-edited row must not make a package uninstallable, the
        # same posture _load_nav_entries takes.
        return {}
    return {str(row.get("id") or ""): dict(row) for row in rows if row.get("id")}


def _attention_change(
    entry: Mapping[str, Any],
    *,
    existing: Mapping[str, Mapping[str, str]],
    package_id: str,
    installable_object_ids: set[str],
    installable_collections: set[str],
    base_dir: Path,
    warnings: list[str],
) -> dict[str, Any]:
    live = existing.get(entry["id"])
    if live is None:
        action = "create"
    elif all(str(live.get(field) or "") == str(entry[field])
             for field in _ATTENTION_PACKAGE_FIELDS):
        # Every package-owned field is compared, nav_id and severity
        # included, so a plan that says "unchanged" is one where nothing
        # at all is about to be written.
        action = "unchanged"
    else:
        action = "update"

    if entry["collection"]:
        if (entry["collection"] not in installable_collections
                and not (base_dir / "schemas" / f"{entry['collection']}.json").is_file()):
            # Same failure, same answer: a count of a collection that will
            # not exist reads zero forever.
            warnings.append(
                f"Attention source {entry['id']} counts a collection this install "
                f"will not provide: {entry['collection']}"
            )
    elif entry["object_id"] not in installable_object_ids:
        # A counter aimed at an object that will not exist reads as zero
        # forever, and a queue that reads zero forever is indistinguishable
        # from a queue that is empty. That silent failure is the entire
        # reason this section exists, so it blocks the install.
        warnings.append(
            f"Attention source {entry['id']} targets an object this install "
            f"will not provide: {entry['object_id']}"
        )

    # Two packages writing one attention_sources row is two definitions of
    # what needs a human, where whichever installed last silently wins.
    # Unlike nav there is no path-collision rule: two queues legitimately
    # point at one list (an orders page can be both "to pick" and "to
    # invoice"), and blocking that would be a false blocker.
    owner = str((live or {}).get("package") or "")
    if owner and owner != package_id:
        warnings.append(
            f"Attention source {entry['id']} is already registered by another "
            f"package: {owner}"
        )

    return {
        "id": entry["id"],
        # The declaration's three keys only when there is a declaration, so
        # a provider entry's plan reads exactly as it always has.
        **{field: entry[field] for field in _ATTENTION_PACKAGE_FIELDS
           if entry[field] or field not in _ATTENTION_OPTIONAL_FIELDS},
        "exists": live is not None,
        "action": action,
    }


def _stale_schema_owner(
    collection: str,
    *,
    installing: str,
    root: Path | str | None,
    base_dir: Path,
) -> str | None:
    """The installed package that owns `collection`'s schema when this tree
    ships a different one for it, else None.

    A package may write rows into a collection another package owns
    (app-nav's `attention_sources`, written by whichever package declares a
    queue). Those rows are written under the schema the box has installed,
    and after an upgrade that is the OLD one until the owner is reinstalled:
    2026.11v3's attention_sources required `object_id`, which the declared
    counts that came after it do not have. Install order, which an
    alphabetical deploy loop leaves to the package names, must not decide
    whether such a row can be written, and the old schema is not the judge
    of a row written for the new one -- so a caller that finds an owner here
    defers its rows (the owner's install writes them, see
    _register_installed_declarations) instead of refusing the whole install.
    Judged by the owner's recorded baseline against the schema its manifest
    ships under `root`, so an operator's own edit to the live schema is
    neither seen nor overwritten.
    """
    if root is None:
        return None
    baselines = object_package_baselines.list_baselines(base_dir=base_dir)
    for owner_id, baseline in sorted(baselines.items()):
        if owner_id == installing or not validate_package_id(owner_id):
            continue
        installed_body = (baseline.get("schema_bodies") or {}).get(collection)
        if installed_body is None:
            continue
        owner_dir = Path(root) / owner_id
        try:
            owner = _load_package(owner_id, owner_dir)
            for entry in owner["schemas"]:
                if entry["collection"] != collection:
                    continue
                payload = json.loads(_package_file(owner_dir, entry["path"]).read_text(encoding="utf-8"))
                shipped = object_schemas.normalize_declaration(collection, payload)
                return None if shipped == installed_body else owner_id
        except (InvalidPackageManifestError, InvalidPackageIdError, PackageInstallError,
                OSError, ValueError):
            continue
    return None


def _apply_attention(
    attention: Iterable[Mapping[str, Any]],
    planned: Iterable[Mapping[str, Any]],
    *,
    package_id: str,
    base_dir: Path,
    roots: Iterable[Path] | None = None,
    root: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Register the package's queues in the `attention_sources` collection.

    Two things are deliberately preserved across an install:

    **The operator's `operator_muted`** -- the one column an install never
    writes on an existing row. The package declares what a queue MEANS;
    the operator decides whether this deployment wants to be told about
    it, and an upgrade that silently un-mutes a counter somebody turned
    off is the same class of incident as one that restarts a paused
    nightly pass.

    **Somebody else's row** -- sources this package did not register are
    not touched and not deleted. Removing an `attention` entry from a
    manifest leaves the row alone, matching the rest of install:
    deregistering never destroys. (The rollup pass is what stops feeding
    a stale row, because it only executes providers it can still resolve.)

    A missing `attention_sources` collection is reported and skipped
    rather than raised. The home screen is not a dependency of being
    installable.

    A box upgraded from an older release can hold an older
    `attention_sources` schema than the one app-nav ships in this tree
    (`object_id` was required before declared counts). Given `root`, rows
    are then deferred -- status `skipped`, with `stale_schema_owner` -- rather
    than judged by a schema the owner is about to replace; app-nav's install
    registers them (_register_installed_declarations). Against a current
    schema a real validation error still raises and refuses the install.
    """
    entries = list(attention)
    plans = list(planned)
    if not entries:
        return []

    existing = _load_attention_sources(base_dir, roots=roots)
    if existing is None:
        return [
            {**plan, "status": "skipped",
             "reason": f"{ATTENTION_COLLECTION} collection is not installed"}
            for plan in plans
        ]
    owner = _stale_schema_owner(ATTENTION_COLLECTION, installing=package_id,
                                root=root, base_dir=base_dir)
    if owner is not None:
        return [
            {**plan, "status": "skipped", "stale_schema_owner": owner,
             "reason": f"the installed {ATTENTION_COLLECTION} schema is older than the one "
                       f"{owner} ships; installing {owner} registers this"}
            for plan in plans
        ]

    applied = []
    for entry, plan in zip(entries, plans, strict=True):
        live = existing.get(entry["id"])
        # A provider entry writes no declaration columns, unless it is
        # replacing a declaration that has to be cleared.
        row = {"package": package_id,
               **{field: entry[field] for field in _ATTENTION_PACKAGE_FIELDS
                  if entry[field] or field not in _ATTENTION_OPTIONAL_FIELDS
                  or str((live or {}).get(field) or "")}}
        if live is None:
            object_records.create_collection_record(
                ATTENTION_COLLECTION,
                {"id": entry["id"], "operator_muted": "false", **row},
                base_dir=base_dir, roots=roots, actor=f"package:{package_id}",
            )
            status = "written"
        elif all(str(live.get(field) or "") == row[field] for field in row):
            status = "unchanged"
        else:
            # `row` carries no operator_muted key at all, so the update
            # cannot reach that column even by accident.
            object_records.update_collection_record(
                ATTENTION_COLLECTION, entry["id"], row,
                base_dir=base_dir, roots=roots, actor=f"package:{package_id}",
            )
            status = "updated"

        applied.append({**plan, "status": status,
                        "destination": f"collections/{ATTENTION_COLLECTION}/{entry['id']}"})
    return applied


def _installed_declarations(
    package_id: str,
    baseline: Mapping[str, Any],
    *,
    root: Path | str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """(nav, attention) an installed package declared, or None if unknown.

    From its baseline when the install recorded them. A baseline stamped
    before they were recorded falls back to the manifest under `root`, but
    only when that manifest is the version installed: a newer manifest on
    disk would register doors and queues for code this box does not run.
    """
    nav, attention = baseline.get("nav"), baseline.get("attention")
    if isinstance(nav, list) and isinstance(attention, list):
        return ([dict(e) for e in nav if isinstance(e, Mapping)],
                [dict(e) for e in attention if isinstance(e, Mapping)])
    try:
        package = _load_package(package_id, _package_dir(package_id, root))
    except (InvalidPackageIdError, InvalidPackageManifestError, PackageNotFoundError,
            OSError, ValueError):
        return None
    if str(package.get("version")) != str(baseline.get("version")):
        return None
    return package["nav"], package["attention"]


def _register_installed_declarations(
    installing: str,
    *,
    nav: bool,
    attention: bool,
    root: Path | str,
    base_dir: Path,
    roots: Iterable[Path] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Register the nav entries (when `nav`) and attention sources (when
    `attention`) of every installed package other than `installing` that are
    not registered yet. Returns (what was registered, warnings).

    Only MISSING rows are written: a row that exists -- this package's,
    another package's, or one an operator has hidden or muted -- is left
    exactly as it is, so this cannot undo a choice or settle a collision.
    The rows are written as their own package's (`package` column), the same
    rows that package's install would have written had app-nav been there.
    Runs only when this install provides the registry, so an operator who
    deleted a row sees it come back only when app-nav itself is installed
    again (`operator_hidden` is the way to keep a door off the menu).

    A package whose declarations cannot be known (a baseline from before
    they were recorded, and no manifest of the installed version under
    `root`) is named in a warning rather than skipped in silence.
    """
    if not nav and not attention:
        return [], []
    registered: list[dict[str, Any]] = []
    warnings: list[str] = []
    baselines = object_package_baselines.list_baselines(base_dir=base_dir)
    for other_id, baseline in sorted(baselines.items()):
        if other_id == installing or not validate_package_id(other_id):
            continue
        declared = _installed_declarations(other_id, baseline, root=root)
        if declared is None:
            warnings.append(
                f"{other_id}: what it declares for nav and attention is not recorded "
                f"and its installed version's manifest is not under {root}, so its "
                f"doors and queues (if any) were not registered; reinstall it to "
                f"register them"
            )
            continue
        other_nav, other_attention = declared
        if nav and other_nav:
            live = _load_nav_entries(base_dir, roots=roots)
            missing = [entry for entry in other_nav if live is not None and entry["id"] not in live]
            for item in _apply_nav(missing, [{"id": entry["id"]} for entry in missing],
                                   package_id=other_id, base_dir=base_dir, roots=roots):
                registered.append({"package": other_id, "kind": "nav", **item})
        if attention and other_attention:
            live = _load_attention_sources(base_dir, roots=roots)
            missing = [entry for entry in other_attention
                       if live is not None and entry["id"] not in live]
            for item in _apply_attention(missing, [{"id": entry["id"]} for entry in missing],
                                         package_id=other_id, base_dir=base_dir, roots=roots,
                                         root=root):
                registered.append({"package": other_id, "kind": "attention", **item})
    return registered, warnings


def iter_connectors(*, root: Path | str = PACKAGES_DIR) -> list[dict[str, str]]:
    """Every connector declaration under a package root, each with its module
    resolved to an absolute path proven to live INSIDE its package. Robust to a
    single bad package: a manifest that won't parse, or a module that is missing
    or escapes the package dir, is skipped (never raises) so one bad package
    can't blind the whole reconcile pass."""
    packages_root = Path(root)
    if not packages_root.is_dir():
        return []
    out: list[dict[str, str]] = []
    for path in sorted(packages_root.iterdir(), key=lambda item: item.name):
        if not path.is_dir() or not validate_package_id(path.name):
            continue
        if not (path / MANIFEST_FILE).is_file():
            continue
        try:
            package = _load_package(path.name, path)
        except (InvalidPackageManifestError, InvalidPackageIdError, OSError, ValueError):
            continue
        for decl in package.get("connectors", []):
            status = _package_file_status(path, decl["module"])
            if not status["exists"]:  # missing module, or escapes the package
                continue
            out.append({
                "package_id": package["id"],
                "collection": decl["collection"],
                "module": str((path / decl["module"]).resolve()),
                "entry": decl["entry"],
            })
    return out


def _normalize_dependencies(payload: Any, *, package_id: str) -> list[dict[str, str | None]]:
    entries = _list_field(payload, package_id=package_id, section="dependencies")
    normalized = []
    for entry in entries:
        if isinstance(entry, str):
            dependency_id = entry
            version = None
        else:
            mapping = _entry_mapping(entry, package_id=package_id, section="dependencies")
            dependency_id = _required_text(mapping, "id", package_id=package_id)
            version = _optional_text(mapping.get("version"))
        if not validate_package_id(dependency_id):
            raise InvalidPackageManifestError(f"Invalid package dependency id: {dependency_id}")
        normalized.append({"id": dependency_id, "version": version})
    return normalized


def _object_change(
    entry: Mapping[str, str],
    *,
    package_dir: Path,
    object_roots: Iterable[Path] | None,
    warnings: list[str],
) -> dict[str, Any]:
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package object file: {entry['path']}")
    installed = resolve_object_id(entry["id"], object_roots) is not None
    return {
        "id": entry["id"],
        "path": entry["path"],
        "exists": file_status["exists"],
        "action": "replace" if installed else "create",
        "installed": installed,
    }


def _schema_change(
    entry: Mapping[str, str],
    *,
    package_dir: Path,
    base_dir: Path,
    warnings: list[str],
) -> dict[str, Any]:
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package schema file: {entry['path']}")
    else:
        # Judged in the plan, not only at install, so a dry run says what is
        # wrong and the install is refused before anything is written.
        try:
            payload = json.loads(_package_file(package_dir, entry["path"]).read_text(encoding="utf-8"))
            normalized = object_schemas.normalize_declaration(entry["collection"], payload)
            _refuse_guard_principal_without_dron_0_3(
                package_dir.name, package_dir, entry["path"], normalized)
        except PackageInstallError as exc:
            warnings.append(str(exc))
        except json.JSONDecodeError:
            warnings.append(f"Package schema contains invalid JSON: {entry['path']}")
        except ValueError as exc:
            warnings.append(f"Package schema is invalid: {entry['path']}: {exc}")
    installed = (base_dir / "schemas" / f"{entry['collection']}.json").is_file()
    return {
        "collection": entry["collection"],
        "path": entry["path"],
        "exists": file_status["exists"],
        "action": "replace" if installed else "create",
        "installed": installed,
    }


def _seed_change(
    entry: Mapping[str, str],
    *,
    package_dir: Path,
    base_dir: Path,
    warnings: list[str],
) -> dict[str, Any]:
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package seed file: {entry['path']}")
    installed = (base_dir / "collections" / entry["collection"] / "records.tsv").is_file()
    return {
        "collection": entry["collection"],
        "path": entry["path"],
        "exists": file_status["exists"],
        # Seed is install-once: on an upgrade where the collection already has
        # records, seeding is skipped so live data is preserved (not merged).
        "action": "skip" if installed else "create",
        "installed": installed,
    }


def _migration_change(
    entry: Mapping[str, str],
    *,
    package: str,
    package_dir: Path,
    base_dir: Path,
    warnings: list[str],
) -> dict[str, Any]:
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package migration file: {entry['path']}")
    marker = base_dir / PACKAGE_MIGRATIONS_DIR / package / f"{entry['id']}.json"
    applied = marker.is_file()
    return {
        "id": entry["id"],
        "path": entry["path"],
        "exists": file_status["exists"],
        "action": "skip" if applied else "apply",
        "applied": applied,
    }


def _permission_change(
    entry: Mapping[str, str],
    *,
    package_id: str,
    package_dir: Path,
    base_dir: Path,
    warnings: list[str],
) -> dict[str, Any]:
    change = {
        "path": entry["path"],
        "action": "merge",
        "exists": False,
        "rules": 0,
        "new_rules": 0,
    }
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package permissions file: {entry['path']}")
        return change
    change["exists"] = True

    try:
        rules = _load_permission_rules(package_dir, entry, package_id=package_id)
    except PackageInstallError as exc:
        warnings.append(str(exc))
        return change

    change["rules"] = len(rules)
    try:
        policy = object_permission_store.load_policy(base_dir)
        existing_keys = {_rule_merge_key(rule) for rule in policy.rules}
    except ValueError:
        existing_keys = set()
    change["new_rules"] = sum(1 for rule in rules if _rule_merge_key(rule) not in existing_keys)
    return change


def _load_permission_rules(
    package_dir: Path,
    entry: Mapping[str, str],
    *,
    package_id: str,
) -> list[object_permissions.PermissionRule]:
    return _load_permission_fragment(package_dir, entry, package_id=package_id)[0]


_PERMISSION_FILE_KEYS = ("$schema", "rules", "retracted")


def _load_permission_fragment(
    package_dir: Path,
    entry: Mapping[str, str],
    *,
    package_id: str,
) -> tuple[list[object_permissions.PermissionRule], list[object_permissions.PermissionRule]]:
    """One fragment file as (rules it ships, rules it retracts).

    `retracted` is optional and has the same rule shape as `rules`; see
    `_permission_retractions` for what it does and why it exists. Every rule
    is held to DRON first (`object_permissions.check_rule_declaration`), so a
    rule that would not do what it says refuses the install instead.
    """
    source = _package_file(package_dir, entry["path"])
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageInstallError(
            f"Package permissions file contains invalid JSON: {entry['path']}"
        ) from exc

    path = entry["path"]
    # DRON has one shape for a rules file: an object with `rules` and an
    # optional `retracted` (dron/dron-permissions.schema.json). A bare list,
    # or a misspelt `retracted`, used to load as if it were right -- the
    # second silently withdrawing nothing.
    if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
        raise PackageInstallError(
            f"Package permissions file must contain an object with a rules list: {path}"
        )
    for key in payload:
        if key not in _PERMISSION_FILE_KEYS:
            raise PackageInstallError(
                f"Package permissions file {path}: unknown key {key!r}"
                f"{object_permissions.did_you_mean(key, _PERMISSION_FILE_KEYS)}"
            )
    retracted_payload = payload.get("retracted", [])
    if not isinstance(retracted_payload, list):
        raise PackageInstallError(
            f"Package permissions retracted must be a list: {path}"
        )

    def parse(section: str, label: str, plural: str) -> list[object_permissions.PermissionRule]:
        parsed = []
        for number, rule_payload in enumerate(payload.get(section, []), start=1):
            where = f"{path} {label} {number}"
            if not isinstance(rule_payload, dict):
                raise PackageInstallError(f"Package {plural} must be objects: {where}")
            try:
                object_permissions.check_rule_declaration(rule_payload)
                parsed.append(object_permissions.rule_from_dict({**rule_payload, "package": package_id}))
            except ValueError as exc:
                raise PackageInstallError(f"Package {label.replace('rule', 'permission rule')} is invalid: {where}: {exc}") from exc
        return parsed

    return (parse("rules", "rule", "permission rules"),
            parse("retracted", "retracted rule", "permissions retracted rules"))


def _package_permission_rules(
    package: Mapping[str, Any],
    package_dir: Path,
    *,
    package_id: str,
) -> tuple[list[object_permissions.PermissionRule], list[object_permissions.PermissionRule]]:
    """Everything a package ships and everything it retracts, across all of
    its fragment files.

    Retirement is decided per PACKAGE, not per file: a rule moved from one
    fragment to another has not been retired. A rule that is both shipped
    and retracted is a contradiction the installer will not guess about --
    whichever it applied last would win -- so it blocks the install like any
    other invalid fragment.
    """
    shipped: list[object_permissions.PermissionRule] = []
    retracted: list[object_permissions.PermissionRule] = []
    for entry in package["permissions"]:
        rules, gone = _load_permission_fragment(package_dir, entry, package_id=package_id)
        shipped.extend(rules)
        retracted.extend(gone)
    _refuse_require_without_dron_0_3(package_id, package_dir, shipped + retracted)
    shipped_keys = {_rule_merge_key(rule) for rule in shipped}
    for rule in retracted:
        if _rule_merge_key(rule) in shipped_keys:
            target = rule.collection or rule.object_id or "everything"
            raise PackageInstallError(
                f"Package {package_id} both ships and retracts a permission rule: "
                f"{rule.effect} {rule.principal} {sorted(rule.actions)} on {target}"
            )
    return shipped, retracted


# The DRON minor that added `"effect": "require"` (docs/dron.md, "Versioning").
_REQUIRE_SINCE = (0, 3)


def _refuse_require_without_dron_0_3(
    package_id: str,
    package_dir: Path,
    rules: list[object_permissions.PermissionRule],
) -> None:
    """A package that ships (or retracts) a require rule must say it was
    written for DRON 0.3 or later.

    WHY ENFORCE IT. A require only narrows, and no server drops one
    silently: a server before 0.3 refuses the unknown effect at install (and
    one older than the DRON checks fails to read the rule at all). What the
    key buys is the reason. On an 0.2 server a package declaring "0.3" is
    refused with "written for DRON 0.3 and this server reads DRON 0.2;
    upgrade the server", the cause; one without the key gets "effect
    'require' is not 'allow' or 'deny'", which reads as a typo in the
    package. Insisting here costs an author one line, and every package that
    ships a require then announces the version it needs, which is what the
    `dron` key is for. A package declaring 0.2 or 0.1, or nothing, installs
    exactly as before when it has no require rule.

    The manifest was already read and its `dron` judged (_refuse_unreadable_
    dron_version) by the time rules are loaded; it is read again here
    rather than carried in the normalised manifest, whose shape GET
    /packages/<id> serves."""
    if not any(rule.effect == "require" for rule in rules):
        return
    said = _declared_dron_short_of(package_dir, _REQUIRE_SINCE)
    if said is None:
        return
    raise PackageInstallError(
        f"Package {package_id} ships a require rule (\"effect\": \"require\", DRON "
        f"{_REQUIRE_SINCE[0]}.{_REQUIRE_SINCE[1]}) but its {MANIFEST_FILE} {said}; add "
        f'"dron": "{DRON_VERSION}" so a server that cannot read require refuses the package by its '
        "version instead of by the rule. Nothing was installed."
    )


def _declared_dron_short_of(package_dir: Path, since: tuple[int, int]) -> str | None:
    """None when the package's manifest declares DRON ``since`` or later;
    otherwise what it declares, as the refusal says it."""
    try:
        declared = json.loads((package_dir / MANIFEST_FILE).read_text()).get("dron")
    except (OSError, ValueError, AttributeError):
        declared = None
    match = _DRON_VERSION_RE.fullmatch(declared) if isinstance(declared, str) else None
    if match is not None and (int(match.group(1)), int(match.group(2))) >= since:
        return None
    return f'declares "dron": {json.dumps(declared)}' if declared is not None else "declares no dron version"


# The DRON minor that let a transition guard name a principal (owner
# decision A6; docs/dron.md, "Versioning").
_GUARD_PRINCIPAL_SINCE = (0, 3)


def _refuse_guard_principal_without_dron_0_3(
    package_id: str,
    package_dir: Path,
    path: str,
    schema: Mapping[str, Any],
) -> None:
    """A package whose schema names a principal on a transition guard must
    say it was written for DRON 0.3 or later, for the reason a require rule
    must (_refuse_require_without_dron_0_3): a server that cannot read the
    key refuses the schema for an "unexpected key", which reads as a typo,
    where the declared version gives the real reason. A guard only narrows,
    so no server ever drops one silently; the version is about the message.
    """
    named = any(
        isinstance(entry, Mapping) and "principal" in entry
        for field in schema.get("fields") or ()
        if isinstance(field, Mapping) and isinstance(field.get("transitions"), Mapping)
        for entries in field["transitions"].values()
        for entry in entries
    )
    if not named:
        return
    said = _declared_dron_short_of(package_dir, _GUARD_PRINCIPAL_SINCE)
    if said is None:
        return
    raise PackageInstallError(
        f"Package {package_id} schema {path} names a principal on a transition guard (DRON "
        f"{_GUARD_PRINCIPAL_SINCE[0]}.{_GUARD_PRINCIPAL_SINCE[1]}) but its {MANIFEST_FILE} {said}; "
        f'add "dron": "{DRON_VERSION}" so a server that cannot read guard principals refuses the '
        "package by its version instead of by the key. Nothing was installed."
    )


def _rule_merge_key(rule: object_permissions.PermissionRule) -> str:
    payload = object_permissions.rule_to_dict(rule)
    payload.pop("reason", None)
    payload.pop("package", None)
    return json.dumps(payload, sort_keys=True)


# ---------------------------------------------------------------------------
# Retiring rules a package no longer ships
#
# THE PROBLEM. _merge_permission_rules only appends. A package that deleted
# a rule (2026-11-28: fourteen public execute grants for objects nothing
# ships) or tightened one (template_runs and thread_comments reads gained a
# row filter -- a different rule, by the merge key) fixed FRESH installs
# only. A box that already had the package kept the old, wider rule beside
# the new one, and an allow that is still in the policy still allows.
#
# WHAT IS KNOWN ABOUT A LIVE RULE. Its `package` tag: who appended it. That
# has been stamped since the first merge, but it is not enough on its own to
# remove anything, because the operator edits policy by GET / change / PUT
# and the tag rides along: a rule tagged app-notes that app-notes does not
# ship is EITHER what an old app-notes shipped OR the operator's edit of it.
# Removing every such rule would undo the operator's work on every upgrade
# (docs/upgrade-and-customization.md: an upgrade replaces the package layer
# and never the local one).
#
# SO A RULE IS REMOVED ONLY WHEN TWO THINGS AGREE: the live rule is tagged
# as this package's, AND it is identical (the merge key: everything but
# `reason`) to a rule this package is KNOWN to have shipped and no longer
# ships. "Known" comes from one of two places:
#
#   1. the recorded baseline (`permissions` in data/package_baselines/
#      <id>.json, written by every install from now on): what the installed
#      version shipped. Baseline minus shipped is retired automatically, the
#      same three-way comparison objects and schemas already get.
#   2. the fragment's `retracted` list: rules an earlier version shipped,
#      written out by the package author. This is the only thing that
#      reaches a box installed before (1) existed, which has no record of
#      what it was given.
#
# An operator's edit changes the key, so it matches neither; an operator's
# own rule has no tag. Both are left and REPORTED, as is a tagged rule
# nothing accounts for (`unaccounted`): the installer says what it saw and
# a person decides. GET /permissions/unshipped lists them at any time.
#
# WHAT WAS REJECTED.
#   - Treating the tag as ownership and dropping every tagged rule the
#     package does not ship: see above, it destroys edits.
#   - Removing an untagged rule identical to a retired one. It was in the
#     policy before the package was installed (the merge skipped it and
#     never tagged it), so it is the operator's; it is reported instead,
#     because it is now the only thing keeping that grant alive.
#   - Withholding a rule the operator deleted. Re-adding a shipped rule that
#     is missing is the existing append behaviour and is left alone here: a
#     reinstall is also how a wiped policy gets its package rules back.
#
# Two packages may ship the same rule; only the first to install is tagged.
# When that one retires the rule and another installed package's baseline
# still lists it, the rule changes hands instead of disappearing.
# ---------------------------------------------------------------------------


def _rule_baseline_payload(rule: object_permissions.PermissionRule) -> dict[str, Any]:
    payload = object_permissions.rule_to_dict(rule)
    payload.pop("package", None)
    return payload


def _baseline_permission_rules(
    baseline: Mapping[str, Any] | None,
) -> list[object_permissions.PermissionRule] | None:
    """The rules a recorded baseline says were shipped, or None when it does
    not say (no baseline, one from before permissions were recorded, or one
    that cannot be read as rules). None means "unknown", never "no rules"."""
    if not isinstance(baseline, Mapping) or "permissions" not in baseline:
        return None
    recorded = baseline["permissions"]
    if not isinstance(recorded, list):
        return None
    try:
        return [object_permissions.rule_from_dict(payload) for payload in recorded]
    except ValueError:
        return None


def _other_package_shippers(package_id: str, *, base_dir: Path) -> dict[str, str]:
    """merge key -> another installed package whose baseline lists that rule."""
    shippers: dict[str, str] = {}
    baselines = object_package_baselines.list_baselines(base_dir=base_dir)
    for other_id, baseline in sorted(baselines.items()):
        if other_id == package_id:
            continue
        for rule in _baseline_permission_rules(baseline) or ():
            shippers.setdefault(_rule_merge_key(rule), other_id)
    return shippers


def _permission_retractions(
    policy_rules: Iterable[object_permissions.PermissionRule],
    *,
    package_id: str,
    shipped: Iterable[object_permissions.PermissionRule],
    retracted: Iterable[object_permissions.PermissionRule],
    baseline_rules: Iterable[object_permissions.PermissionRule] | None,
    other_shippers: Callable[[], Mapping[str, str]],
) -> tuple[list[dict[str, Any]], tuple[object_permissions.PermissionRule, ...]]:
    """Decide what an install does to the rules already in the policy.

    Pure: returns (report entries, the policy's rules afterwards) and
    writes nothing, so a dry run and an install cannot disagree. New rules
    are not added here (_merge_permission_rules appends them afterwards).

    Each entry is `{"action", "because", "why", "rule"}`:

    - `remove` -- tagged as this package's and identical to a rule it
      retracts (`because: "retracted"`) or shipped at the last install and
      no longer ships (`"no_longer_shipped"`).
    - `reassign` -- the same, but another installed package still ships the
      rule (`"still_shipped_by:<id>"`): the tag moves to it.
    - `keep` -- left in place and worth a person's attention: an untagged
      rule identical to a retired one (`"operator_rule"`), or a rule tagged
      as this package's that it neither ships nor retires
      (`"unaccounted"`).
    """
    shipped_keys = {_rule_merge_key(rule) for rule in shipped}
    retire: dict[str, tuple[str, str]] = {}
    for rule in retracted:
        retire[_rule_merge_key(rule)] = (
            "retracted",
            rule.reason or "retracted by the package",
        )
    for rule in baseline_rules or ():
        key = _rule_merge_key(rule)
        if key not in shipped_keys:
            retire.setdefault(
                key,
                ("no_longer_shipped", "shipped by the installed version and not by this one"),
            )

    entries: list[dict[str, Any]] = []
    remaining: list[object_permissions.PermissionRule] = []
    shippers: Mapping[str, str] | None = None
    for rule in policy_rules:
        key = _rule_merge_key(rule)
        payload = object_permissions.rule_to_dict(rule)
        if key in retire and rule.package == package_id:
            because, why = retire[key]
            if shippers is None:
                shippers = other_shippers()
            other = shippers.get(key)
            if other is not None:
                entries.append({
                    "action": "reassign",
                    "because": f"still_shipped_by:{other}",
                    "why": f"{why}; {other} still ships it, so it is now recorded as {other}'s",
                    "rule": payload,
                })
                remaining.append(replace(rule, package=other))
            else:
                entries.append({"action": "remove", "because": because, "why": why, "rule": payload})
            continue
        if key in retire and rule.package is None:
            entries.append({
                "action": "keep",
                "because": "operator_rule",
                "why": (
                    f"identical to a rule {package_id} has withdrawn ({retire[key][1]}), but "
                    "not recorded as installed by it, so it is treated as yours and left in "
                    "place; delete it from the policy if you do not want it"
                ),
                "rule": payload,
            })
        elif key not in retire and rule.package == package_id and key not in shipped_keys:
            entries.append({
                "action": "keep",
                "because": "unaccounted",
                "why": (
                    f"recorded as installed by {package_id}, which neither ships nor "
                    "retracts it: either edited by hand, or shipped by a version from "
                    "before this box recorded what packages ship. Left in place; delete "
                    "it, or remove its package tag to keep it as your own"
                ),
                "rule": payload,
            })
        remaining.append(rule)
    return entries, tuple(remaining)


def _plan_permission_retractions(
    package_id: str,
    *,
    shipped: list[object_permissions.PermissionRule],
    retracted: list[object_permissions.PermissionRule],
    baseline: Mapping[str, Any] | None,
    policy: object_permissions.PermissionPolicy,
    base_dir: Path,
) -> tuple[list[dict[str, Any]], tuple[object_permissions.PermissionRule, ...]]:
    return _permission_retractions(
        policy.rules,
        package_id=package_id,
        shipped=shipped,
        retracted=retracted,
        baseline_rules=_baseline_permission_rules(baseline),
        other_shippers=lambda: _other_package_shippers(package_id, base_dir=base_dir),
    )


_RETRACTION_STATUS = {"remove": "removed", "reassign": "reassigned", "keep": "kept"}


def _apply_permission_retractions(
    package_id: str,
    *,
    shipped: list[object_permissions.PermissionRule],
    retracted: list[object_permissions.PermissionRule],
    baseline: Mapping[str, Any] | None,
    base_dir: Path,
) -> list[dict[str, Any]]:
    """Retire this package's withdrawn rules from the policy; return the
    report entries with a `status`. Runs BEFORE the merge appends this
    version's rules, so a tightened rule is never in force beside the wide
    one it replaces, not even between the two writes.

    The load-plan-save runs under the policy writers' lock
    (object_permission_store.policy_write_lock), so a save made meanwhile
    by an operator, another install or a restore is neither lost nor torn."""
    with object_permission_store.policy_write_lock(base_dir):
        return _apply_permission_retractions_locked(
            package_id, shipped=shipped, retracted=retracted, baseline=baseline, base_dir=base_dir)


def _apply_permission_retractions_locked(
    package_id: str,
    *,
    shipped: list[object_permissions.PermissionRule],
    retracted: list[object_permissions.PermissionRule],
    baseline: Mapping[str, Any] | None,
    base_dir: Path,
) -> list[dict[str, Any]]:
    try:
        policy = object_permission_store.load_policy(base_dir)
    except ValueError:
        if shipped or retracted or _baseline_permission_rules(baseline):
            raise
        # A package with no rules, now or at its last install, has nothing
        # to retire and nothing to merge; an unreadable policy was never its
        # install's to fail on, and still is not.
        return []
    entries, remaining = _plan_permission_retractions(
        package_id,
        shipped=shipped,
        retracted=retracted,
        baseline=baseline,
        policy=policy,
        base_dir=base_dir,
    )
    if any(entry["action"] != "keep" for entry in entries):
        # replace(), not a policy built field by field: every other key
        # (`combining` included) is the operator's, and an install that
        # rebuilt the policy without it would switch a box back to legacy.
        object_permission_store.save_policy(replace(policy, rules=remaining), base_dir=base_dir)
    return [{**entry, "status": _RETRACTION_STATUS[entry["action"]]} for entry in entries]


def unshipped_permission_rules(
    *,
    roots: Iterable[Path | str] = (PACKAGES_DIR,),
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """The rules in the active policy that no installed package ships.

    The standing answer to "what is in my policy that did not come from the
    apps I have, as they are now?" -- what an upgrade's `permission_
    retractions` reports per package, for the whole box at once and without
    installing anything. Read-only.

    An installed package is one with a recorded baseline; what it ships is
    read from its package directory under `roots` (first root that has it
    wins, the way the server resolves a package id). Each listed rule has a
    `state`:

    - `operator` -- no package tag: written by hand, or by a tool.
    - `retracted` -- tagged for an installed package whose files retract it:
      the next install of that package removes it.
    - `unaccounted` -- tagged for an installed package that neither ships
      nor retracts it: an edited package rule, or one from an older version.
    - `package_missing` -- tagged for a package that is not installed, or
      whose files are not on this box.

    A listed rule that is "wide" (an allow for `registered` or `public` with
    no collection and no object_id) also carries a one-line `wide`
    explanation, and `wide_rules` lists every such rule in the policy,
    listed or not. The starter policy used to ship one; it has no package
    tag, so no retraction removes it.

    A rule identical to one an installed package ships is not listed,
    whoever it is tagged for. Raises ValueError for an unreadable policy.
    """
    base = resolve_base_dir(base_dir)
    policy = object_permission_store.load_policy(base)
    installed = sorted(object_package_baselines.list_baselines(base_dir=base))

    shipped_keys: set[str] = set()
    retracted_keys: dict[str, set[str]] = {}
    readable: set[str] = set()
    warnings: list[str] = []
    for package_id in installed:
        if not validate_package_id(package_id):
            continue
        package_dir = next(
            (Path(root) / package_id for root in roots
             if (Path(root) / package_id / MANIFEST_FILE).is_file()),
            None,
        )
        if package_dir is None:
            continue
        try:
            package = _load_package(package_id, package_dir)
            shipped, retracted = _package_permission_rules(
                package, package_dir, package_id=package_id)
        except (InvalidPackageManifestError, PackageInstallError, PackageNotFoundError) as exc:
            warnings.append(f"{package_id}: {exc}")
            continue
        readable.add(package_id)
        shipped_keys.update(_rule_merge_key(rule) for rule in shipped)
        retracted_keys[package_id] = {_rule_merge_key(rule) for rule in retracted}

    listed = []
    for index, rule in enumerate(policy.rules):
        key = _rule_merge_key(rule)
        if key in shipped_keys:
            continue
        if rule.package is None:
            state = "operator"
        elif rule.package not in readable:
            state = "package_missing"
        elif key in retracted_keys[rule.package]:
            state = "retracted"
        else:
            state = "unaccounted"
        entry = {
            "index": index,
            "state": state,
            "package": rule.package,
            "rule": object_permissions.rule_to_dict(rule),
        }
        why = object_permissions.wide_rule_reason(rule)
        if why is not None:
            entry["wide"] = why
        listed.append(entry)
    return {
        "rules": listed,
        "count": len(listed),
        "policy_rules": len(policy.rules),
        "installed_packages": installed,
        "wide_rules": wide_permission_rules(policy),
        # DRON mistakes in the stored file the engine reads loosely (a key it
        # ignores, a deny that never applies): object_permissions.stored_
        # policy_findings. Indexes are positions in GET /permissions/policy.
        "findings": object_permission_store.stored_policy_findings(base),
        "warnings": warnings,
    }


def wide_permission_rules(policy: object_permissions.PermissionPolicy) -> list[dict[str, Any]]:
    """Every rule in the policy that is "wide" (object_permissions.wide_rule_
    reason), listed or not: a package could ship one, and it would still be
    the first thing to read. `index` is the position in GET /permissions/
    policy, which is what a person removing it needs."""
    found = []
    for index, rule in enumerate(policy.rules):
        why = object_permissions.wide_rule_reason(rule)
        if why is not None:
            found.append({
                "index": index,
                "package": rule.package,
                "why": why,
                "rule": object_permissions.rule_to_dict(rule),
            })
    return found


def _merge_permission_rules(
    rules: list[object_permissions.PermissionRule],
    *,
    base_dir: Path,
) -> tuple[int, int]:
    """Append new package rules to the policy; return (total, newly added).

    Append-only on purpose: what a package no longer ships is retired
    separately and first, by _apply_permission_retractions. The
    load-merge-save runs under the policy writers' lock."""
    with object_permission_store.policy_write_lock(base_dir):
        return _merge_permission_rules_locked(rules, base_dir=base_dir)


def _merge_permission_rules_locked(
    rules: list[object_permissions.PermissionRule],
    *,
    base_dir: Path,
) -> tuple[int, int]:
    policy = object_permission_store.load_policy(base_dir)
    existing_keys = {_rule_merge_key(rule) for rule in policy.rules}

    added = []
    for rule in rules:
        if _rule_merge_key(rule) in existing_keys:
            continue
        added.append(rule)
        existing_keys.add(_rule_merge_key(rule))

    if added:
        # replace(): keeps every key of the policy but its rules (see the
        # retraction save above; `combining` must survive an install).
        merged = replace(policy, rules=tuple(policy.rules) + tuple(added))
        object_permission_store.save_policy(merged, base_dir=base_dir)

    return len(rules), len(added)


def _path_change(
    entry: Mapping[str, str],
    *,
    package_dir: Path,
    section: str,
    action: str,
    warnings: list[str],
) -> dict[str, Any]:
    file_status = _package_file_status(package_dir, entry["path"])
    if not file_status["exists"]:
        warnings.append(f"Missing package {section} file: {entry['path']}")
    return {
        "path": entry["path"],
        "exists": file_status["exists"],
        "action": action,
    }


def _package_file_status(package_dir: Path, relative_path: str) -> dict[str, bool]:
    package_root = package_dir.resolve()
    candidate = package_dir / relative_path
    resolved = candidate.resolve(strict=False)
    inside = resolved == package_root or package_root in resolved.parents
    return {
        "exists": inside and candidate.is_file(),
        "inside_package": inside,
    }


def _install_blockers(
    plan: Mapping[str, Any],
    *,
    package: Mapping[str, Any],
    allow_replace: bool,
) -> list[str]:
    blockers = [str(warning) for warning in plan.get("warnings", [])]

    if package["migrations"]:
        blockers.append("Package migration execution is not implemented yet")

    if not allow_replace:
        for entry in plan["objects"]:
            if entry["action"] == "replace":
                blockers.append(f"Object already exists; set allow_replace=true: {entry['id']}")
        for entry in plan["schemas"]:
            if entry["action"] == "replace":
                blockers.append(
                    f"Schema already exists; set allow_replace=true: {entry['collection']}"
                )

    # Existing seed data is NOT a blocker: seed is install-once, so an upgrade
    # of an already-installed package skips seeding and preserves live records
    # (see the seed apply step). This is what makes "upgrade the app, keep the
    # data" work — the package ships code + schema + a seed template, while the
    # records live outside the package in the server's data dir.

    return blockers


def _package_file(package_dir: Path, relative_path: str) -> Path:
    status = _package_file_status(package_dir, relative_path)
    if not status["inside_package"]:
        raise PackageInstallError(f"Package file escapes package directory: {relative_path}")
    if not status["exists"]:
        raise PackageInstallError(f"Package file does not exist: {relative_path}")
    return package_dir / relative_path


def _object_destination(entry: Mapping[str, str], object_root: Path) -> Path:
    relative = Path(entry["path"])
    if relative.parts and relative.parts[0] == "objects":
        relative = Path(*relative.parts[1:])
    if not relative.parts or relative.suffix != ".py":
        raise PackageInstallError(f"Package object path must point to a Python file: {entry['path']}")
    destination = object_root / relative
    _ensure_inside(destination, object_root, label="object")
    return destination


def _ensure_inside(path: Path, root: Path, *, label: str) -> None:
    resolved_path = path.resolve(strict=False)
    resolved_root = root.resolve(strict=False)
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise PackageInstallError(f"Package {label} destination escapes its root: {path}") from exc


def _root_for_path(path: Path | None, roots: Iterable[Path]) -> Path | None:
    if path is None:
        return None
    for root in roots:
        try:
            _ensure_inside(path, root, label="object")
        except PackageInstallError:
            continue
        return root
    return None


def _seed_refusal(record_id: str, exc: Exception) -> dict[str, str]:
    """How a merged seed row the collection refused is reported."""
    if isinstance(exc, object_records.UniqueConstraintError):
        code = "unique_violation"
    elif isinstance(exc, object_records.RecordLockedError):
        code = "record_locked"
    elif isinstance(exc, object_records.CheckRefusedError):
        code = exc.code
    elif isinstance(exc, ValueError):
        code = "invalid_record"
    else:
        code = type(exc).__name__
    return {"id": record_id, "code": code, "error": str(exc)[:300]}


def _seed_unique_violations(collection: str, *, base_dir: Path) -> list[dict[str, Any]] | None:
    """The `unique` keys more than one row of a just-written seed holds,
    or None when the check could not run. Read-only: a report, never a
    gate on an install whose files are already written."""
    try:
        return object_records.find_unique_violations(collection, base_dir=base_dir)
    except Exception:  # noqa: BLE001 -- a report, never a gate
        return None


def _seed_meets_locked_checks(collection: str, content: bytes, *, base_dir: Path) -> bool:
    """True when a fresh seed must go row by row: its collection's schema
    declares locked_checks and the file has at least one data row. A
    header-only seed has nothing to check and is copied as before."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir)
    except Exception:  # noqa: BLE001 -- no schema: nothing declared
        return False
    if not schema.get("locked_checks"):
        return False
    lines = [line for line in content.decode("utf-8", "replace").splitlines() if line.strip()]
    return len(lines) > 1


def _merge_seed_rows(
    collection: str, content: bytes, *, base_dir: Path, package_id: str
) -> tuple[int, list[dict[str, str]]]:
    """Add the seed rows whose id isn't already in ``collection``; leave every
    existing row untouched. Returns (how many were added, the rows the
    collection refused). Seed rows carry explicit ids and created_at, which
    ``create_collection_record`` honors (require_id + preserve_read_only), so
    a re-run adds nothing.

    One bad row never fails the install, but it is not swallowed either: a
    row the collection refuses -- a `unique` key live data already holds, a
    value its schema rejects -- comes back with the refusal, and the install
    result lists it. It used to be a bare ``except: continue``, so the result
    said "merged 1 new row(s)" and a default row the package shipped was
    simply not there, with nothing anywhere saying why."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return 0, [{"id": "", "code": "invalid_encoding",
                    "error": "seed file is not UTF-8; no row of it was merged"}]
    rows = list(csv.DictReader(io.StringIO(text), delimiter="\t"))
    if not rows:
        return 0, []
    try:
        existing = {
            r.get("id")
            for r in object_records.read_collection_records(collection, base_dir=base_dir)
        }
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError, OSError, ValueError):
        existing = set()
    added = 0
    rejected: list[dict[str, str]] = []
    for row in rows:
        record_id = (row.get("id") or "").strip()
        if not record_id or record_id in existing:
            continue
        try:
            object_records.create_collection_record(
                collection, {k: v for k, v in row.items() if v is not None},
                base_dir=base_dir, actor=f"package:{package_id}", preserve_read_only=True,
            )
            existing.add(record_id)
            added += 1
        except Exception as exc:  # noqa: BLE001 -- one bad seed row never fails the install
            rejected.append(_seed_refusal(record_id, exc))
    return added, rejected


_SEED_ROW_UNTRACKED = ("id", "created_at", "updated_at")


def _seed_row_columns(rows: list[dict[str, str]]) -> list[str]:
    header = list(rows[0].keys()) if rows else []
    return [c for c in header if c and c not in _SEED_ROW_UNTRACKED]


def _reconcile_seed_rows(
    collection: str,
    content: bytes,
    *,
    base_dir: Path,
    package_id: str,
    previous: Mapping[str, Any],
    preexisting: set[str],
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    """Refresh seeded rows a new package version changed, never an edited one.

    Seed rows merge by id, so a row that is already there was never touched
    -- which meant a shipped view could not be improved on a box that had it
    (a new id on the same route collides). This is the same three-way idea
    the schemas and permission rules use, per COLUMN of each row:

    - the package's value for a column did not change since the baseline:
      nothing to do, and an operator's edit to it is theirs;
    - it changed, and the live value is still what the install wrote (its
      hash is the baseline's): the row is refreshed to the new value;
    - it changed, but the live value is not what the install wrote, or no
      baseline exists for it (the box was installed before rows were
      tracked) and the live value is not already the shipped one: LEFT ALONE
      and reported under `kept` with the columns, because an edit and an
      old default look the same without a baseline.

    Rows this install created (`id` not in `preexisting`) are only recorded.
    Returns (ids refreshed, kept rows, the new per-row baseline). Hashes,
    not values, are stored, and `id`, `created_at` and `updated_at` are not
    tracked. A refresh the collection refuses is reported as kept, with its
    code, and never fails the install.
    """
    try:
        rows = list(csv.DictReader(io.StringIO(content.decode("utf-8")), delimiter="\t"))
        live_rows = {
            str(row.get("id") or ""): row
            for row in object_records.read_collection_records(collection, base_dir=base_dir)
        }
    except Exception:  # noqa: BLE001 -- the baseline is a convenience, never a gate
        return [], [], dict(previous)
    columns = _seed_row_columns(rows)
    sha = object_package_baselines.sha256_text
    replaced: list[str] = []
    kept: list[dict[str, Any]] = []
    baseline: dict[str, Any] = {}
    for seed in rows:
        record_id = (seed.get("id") or "").strip()
        live = live_rows.get(record_id)
        if not record_id or live is None:
            continue
        old = previous.get(record_id) or {}
        old_shipped = old.get("shipped") or {}
        old_live = old.get("live") or {}
        shipped = dict(old_shipped)
        seen = dict(old_live)
        if record_id not in preexisting:
            shipped = {c: sha(seed.get(c) or "") for c in columns}
            seen = {c: sha(live.get(c) or "") for c in columns}
            baseline[record_id] = {"shipped": shipped, "live": seen}
            continue
        changes: dict[str, str] = {}
        held: list[str] = []
        reason = "edited"
        for column in columns:
            want = seed.get(column) or ""
            have = live.get(column) or ""
            if column in old_shipped and sha(want) == old_shipped[column]:
                continue                      # the package did not change it
            if have == want:
                shipped[column], seen[column] = sha(want), sha(have)
            elif column in old_live and sha(have) == old_live[column]:
                changes[column] = want        # still what the install wrote
            else:
                held.append(column)
                if column not in old_live:
                    reason = "no baseline"
        if changes:
            try:
                stored = object_records.update_collection_record(
                    collection, record_id, changes, base_dir=base_dir,
                    actor=f"package:{package_id}", preserve_read_only=True)
            except Exception as exc:  # noqa: BLE001 -- one row never fails the install
                refusal = _seed_refusal(record_id, exc)
                kept.append({"id": record_id, "reason": f"refused: {refusal['code']}",
                             "columns": sorted(changes)})
            else:
                replaced.append(record_id)
                for column, value in changes.items():
                    shipped[column] = sha(value)
                    seen[column] = sha(stored.get(column) or "")
        if held:
            kept.append({"id": record_id, "reason": reason, "columns": held})
        baseline[record_id] = {"shipped": shipped, "live": seen}
    return replaced, kept, baseline


def _write_file_atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                Path(tmp_name).unlink()
            except FileNotFoundError:
                pass


def _attribute_seed_records(collection: str, *, package_id: str, base_dir: Path) -> None:
    """Emit an attributed "create" change for every row a seed file just wrote.

    Seed writes land the whole records.tsv in one atomic byte-for-byte
    copy (see the seed_writes loop above), bypassing
    object_records.create_collection_record entirely -- so, unlike a
    normal record write, nothing emits a change automatically. This is
    the seed-install side of universal attribution: read the file back
    (install-once, so every row it now holds is a fresh create) and log
    one change per row, attributed to the installing package rather than
    left unattributed.
    """
    try:
        rows = object_records.read_collection_records(collection, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        return
    for row in rows:
        object_record_changes.append_record_change(
            collection=collection,
            record_id=row["id"],
            action="create",
            before=None,
            after=row,
            actor=f"package-install:{package_id}",
            base_dir=base_dir,
        )


def _relative_display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(root.resolve(strict=False)).as_posix()
    except ValueError:
        return path.name


def _safe_relative_path(value: str, *, package_id: str, section: str) -> str:
    if "\x00" in value:
        raise InvalidPackageManifestError(f"Package {section} path contains a null byte: {package_id}")
    path = Path(value)
    if path.is_absolute() or not path.parts:
        raise InvalidPackageManifestError(f"Package {section} path must be relative: {package_id}")
    if any(part in {"", ".", ".."} for part in path.parts):
        raise InvalidPackageManifestError(f"Package {section} path is not safe: {package_id}")
    return path.as_posix()


def _required_text(payload: Mapping[str, Any], key: str, *, package_id: str) -> str:
    value = payload.get(key)
    text = _optional_text(value)
    if text is None:
        raise InvalidPackageManifestError(f"Package manifest requires '{key}': {package_id}")
    return text


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _mapping_field(value: Any, *, package_id: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidPackageManifestError(f"Package compatibility must be an object: {package_id}")
    return dict(value)


def _list_field(value: Any, *, package_id: str, section: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidPackageManifestError(f"Package {section} must be a list: {package_id}")
    return value


def _entry_mapping(value: Any, *, package_id: str, section: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidPackageManifestError(f"Package {section} entries must be objects: {package_id}")
    return value
