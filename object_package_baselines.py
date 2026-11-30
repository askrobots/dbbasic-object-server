"""Package provenance baselines for DBBASIC.

Records what a package shipped — a content hash per object and per schema —
at install time, so "is this customized?" becomes a computable question:
hash the live source/schema and compare to the stamp. Without this stamp a
human's edit cannot be distinguished from the shipped file, and every
upgrade is a coin flip. See docs/upgrade-and-customization.md (Rule 0:
Provenance Baselines), which this module implements.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from object_versions import DEFAULT_DATA_DIR

BASELINES_DIR = "package_baselines"


def sha256_text(text: str) -> str:
    """Return the hex sha256 digest of text, encoded as UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_schema_hash(schema: Mapping[str, Any]) -> str:
    """Return a stable hash for a schema dict regardless of key order."""
    return sha256_text(json.dumps(schema, sort_keys=True, separators=(",", ":")))


def baseline_path(package_id: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the path to the baseline file for a package."""
    return Path(base_dir) / BASELINES_DIR / f"{package_id}.json"


def load_baseline(package_id: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict[str, Any] | None:
    """Return the recorded baseline for a package, or None if absent/unreadable."""
    path = baseline_path(package_id, base_dir=base_dir)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def list_baselines(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict[str, dict[str, Any]]:
    """Every readable recorded baseline, keyed by package id.

    A package with a baseline is an installed package: this directory is the
    only record of that. Unreadable files are skipped, as load_baseline does.
    """
    root = Path(base_dir) / BASELINES_DIR
    if not root.is_dir():
        return {}
    baselines: dict[str, dict[str, Any]] = {}
    for path in sorted(root.glob("*.json")):
        baseline = load_baseline(path.stem, base_dir=base_dir)
        if isinstance(baseline, dict):
            baselines[path.stem] = baseline
    return baselines


def record_baseline(
    package_id: str,
    *,
    version: str,
    objects: Mapping[str, str],
    schemas: Mapping[str, str],
    schema_bodies: Mapping[str, Any] | None = None,
    permissions: Iterable[Mapping[str, Any]] | None = None,
    seed_rows: Mapping[str, Any] | None = None,
    nav: Iterable[Mapping[str, Any]] | None = None,
    attention: Iterable[Mapping[str, Any]] | None = None,
    installed_at: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Stamp a package's baseline (shipped object/schema hashes) and return it.

    `schema_bodies` additionally stores the normalized schema body (not just
    its hash) per collection, so a later upgrade can three-way *merge* field
    lists instead of only detecting a hash mismatch (see
    docs/upgrade-and-customization.md, Rule 3: Data Fields That Survive
    Schema Upgrades).

    `permissions` is the list of permission rules the package shipped, as
    rule dicts. It is what lets the NEXT install tell "a rule this package
    used to ship and no longer does" (retire it) from "a rule somebody else
    wrote" (leave it): the `package` tag on a live rule says who added it,
    not whether it is still the rule that was shipped. The key is written
    only when the caller passes a list, and its ABSENCE is meaningful -- a
    baseline stamped before permissions were recorded says nothing about
    what was shipped, which is not the same as "shipped no rules" (see
    object_packages._permission_retractions).

    `seed_rows` is `{collection: {record_id: {"shipped": {column: sha},
    "live": {column: sha}}}}`: per seeded row and column, the hash of what
    the package shipped and of what the row held right after the install
    wrote it. It is what lets a LATER install tell a column nobody has
    touched (replace it with the new version's) from one an operator edited
    (keep it), without ever storing the values themselves. Absent for a
    baseline stamped before rows were tracked; such a row can only be
    adopted, never replaced (object_packages._reconcile_seed_rows).

    `nav` and `attention` are the normalized `nav` / `attention` entries the
    installed version declared. They are what lets a LATER install of app-nav
    register the doors and queues of packages installed before it
    (object_packages._register_installed_declarations), from what was really
    installed rather than whatever version of the manifest is on disk now.
    Written only when passed; absent on a baseline stamped before they were.
    """
    baseline = {
        "package": package_id,
        "version": version,
        "installed_at": installed_at,
        "objects": dict(objects),
        "schemas": dict(schemas),
        "schema_bodies": {k: v for k, v in (schema_bodies or {}).items()},
    }
    if permissions is not None:
        baseline["permissions"] = [dict(rule) for rule in permissions]
    if seed_rows is not None:
        baseline["seed_rows"] = {
            collection: {rid: dict(entry) for rid, entry in rows.items()}
            for collection, rows in seed_rows.items()
        }
    if nav is not None:
        baseline["nav"] = [dict(entry) for entry in nav]
    if attention is not None:
        baseline["attention"] = [dict(entry) for entry in attention]
    _write_baseline(baseline, baseline_path(package_id, base_dir=base_dir))
    return baseline


def update_artifact(
    package_id: str,
    *,
    kind: str,
    key: str,
    sha: str,
    version: str,
    schema_body: Mapping[str, Any] | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Stamp a single artifact's baseline hash (used by reconcile resolution).

    When `kind == "schema"` and `schema_body` is given, also stamps the
    baseline's stored schema body for `key`, so future upgrades can merge
    against it (see `record_baseline`).
    """
    baseline = load_baseline(package_id, base_dir=base_dir) or {
        "package": package_id,
        "version": version,
        "installed_at": None,
        "objects": {},
        "schemas": {},
        "schema_bodies": {},
    }
    section = "objects" if kind == "object" else "schemas"
    baseline.setdefault("objects", {})
    baseline.setdefault("schemas", {})
    baseline.setdefault("schema_bodies", {})
    baseline[section][key] = sha
    baseline["version"] = version
    baseline["package"] = package_id

    if kind == "schema" and schema_body is not None:
        baseline["schema_bodies"][key] = schema_body

    _write_baseline(baseline, baseline_path(package_id, base_dir=base_dir))
    return baseline


def _write_baseline(baseline: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(baseline, handle, indent=2, sort_keys=True)
        os.replace(tmp_name, path)
    finally:
        try:
            Path(tmp_name).unlink()
        except FileNotFoundError:
            pass
