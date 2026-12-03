import json
import os
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PACKAGES = ROOT / "packages"


# --- running as if an optional extra were not installed -----------------------
#
# DBBASIC_TEST_WITHOUT=cryptography (comma-separated top-level module names)
# runs the suite as a plain `pip install -e ".[test]"` box would, with those
# packages absent even though this environment has them: an import raises
# exactly the ModuleNotFoundError an uninstalled package does. Tests that
# need an extra must skip under it, not fail -- that is the check. (A None
# in sys.modules is not a faithful stand-in: on 3.15 formatting that error
# re-imports the package and crashes pytest's reporting.)

class _Uninstalled:
    def __init__(self, names):
        self.names = names

    def find_spec(self, name, path=None, target=None):
        top = name.partition(".")[0]
        if top in self.names:
            raise ModuleNotFoundError(f"No module named {top!r}", name=top)
        return None


_WITHOUT = {name.strip() for name in os.environ.get("DBBASIC_TEST_WITHOUT", "").split(",") if name.strip()}
if _WITHOUT:
    for _name in [n for n in sys.modules if n.partition(".")[0] in _WITHOUT]:
        del sys.modules[_name]
    sys.meta_path.insert(0, _Uninstalled(_WITHOUT))


_CURRENT = {"monkeypatch": None}

# User objects (u_<uid>_*) run only behind Landlock, as a separate OS user
# started by the root launcher (object_sandbox, object_sandbox_launcher).
# Where either is missing (macOS, CI runners, a Linux box without the
# launcher) the suite runs them through the same worker and proxies without
# the kernel wall, so tests about user-object *behaviour* still run
# everywhere. The sandbox's own tests (tests/test_object_sandbox*.py) set or
# clear this themselves and skip the wall checks where there is no wall.
import object_sandbox as _object_sandbox  # noqa: E402

_NEEDS_UNSAFE_DEV = (_object_sandbox.landlock_abi() < _object_sandbox.MIN_LANDLOCK_ABI
                     or _object_sandbox.launcher_info() is None)


# Settings a deployed box (or its container image) exports. A test that
# inherits one reads that box's objects, packages or admin token instead of
# its own: seven tests failed that way inside the Docker image and passed
# everywhere else. Cleared once, here, before any test or fixture runs: a
# test or a module-scoped fixture that wants one sets it itself, and a
# per-test delenv would take a module-scoped fixture's value away.
for _name in ("DBBASIC_OBJECTS_DIR", "DBBASIC_PACKAGES_DIR", "DBBASIC_ADMIN_TOKEN"):
    os.environ.pop(_name, None)


@pytest.fixture(autouse=True)
def isolated_default_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    if _NEEDS_UNSAFE_DEV:
        monkeypatch.setenv(_object_sandbox.ISOLATION_ENV, _object_sandbox.UNSAFE_DEV)
    _CURRENT["monkeypatch"] = monkeypatch
    yield
    _CURRENT["monkeypatch"] = None


# --- shared TSV fixture staging ---------------------------------------------
#
# A cluster of tests build a data_dir by hand: copy a real package schema
# into schemas/, then write collections/<name>/records.tsv themselves. Many
# of them used to hand-type that header as a literal tab-separated string.
# That string has no connection to the schema it claims to describe, so
# when a field is added to the real schema, the hand-typed header silently
# stops matching field order -- the test keeps passing while exercising a
# column layout that no longer exists in production. schema_header() and
# stage_collection() derive the header from the schema itself so drift is
# structurally impossible.
#
# These are plain functions, not fixtures: `from conftest import
# schema_header, stage_collection` at each call site, so a test's fixture
# setup still reads as ordinary, narrative code rather than disappearing
# behind fixture injection.

def schema_header(package_id, collection):
    """The TSV header line (with trailing newline) for one package
    collection, in the exact field order its real schema declares."""
    schema = json.loads(
        (PACKAGES / package_id / "schemas" / f"{collection}.json").read_text())
    return "\t".join(f["name"] for f in schema["fields"]) + "\n"


def stage_collection(data_dir, package_id, collection, *, rows="", seed=False):
    """Stage one real package collection under `data_dir`: copy its schema
    JSON into schemas/, then create collections/<collection>/records.tsv.

    seed=True copies the package's seed/<collection>.tsv verbatim -- for
    tests that need the seeded reference rows themselves (e.g.
    denominations), not just an empty, correctly-shaped collection.
    Otherwise the file is schema_header() plus `rows`, a caller-supplied
    TSV body already in schema field order (empty for a collection a test
    only needs to exist).
    """
    schema_dir = data_dir / "schemas"
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / f"{collection}.json").write_text(
        (PACKAGES / package_id / "schemas" / f"{collection}.json").read_text())

    coll_dir = data_dir / "collections" / collection
    coll_dir.mkdir(parents=True, exist_ok=True)
    records_path = coll_dir / "records.tsv"
    if seed:
        records_path.write_text(
            (PACKAGES / package_id / "seed" / f"{collection}.tsv").read_text())
    else:
        records_path.write_text(schema_header(package_id, collection) + rows)
    _stage_locked_check_objects(data_dir, package_id, collection)
    return records_path


def _stage_locked_check_objects(data_dir, package_id, collection):
    """A schema that declares `locked_checks` names objects the record layer
    calls on every write, and refuses the write when they are missing (a
    gate that is not there is not "no gate"). Staging the schema without
    them would stage a deployment that cannot write the collection at all,
    so they are staged too: into an override root beside the data dir
    (DBBASIC_OVERRIDES_DIR, searched before any object root), so they are
    found whatever object root the test points at afterwards. The copies
    are the package's own files, byte for byte, so a test that also
    installs the package resolves the same code either way."""
    import os

    schema = json.loads((PACKAGES / package_id / "schemas" / f"{collection}.json").read_text())
    wanted = {check["object"] for check in schema.get("locked_checks") or []}
    if not wanted:
        return
    manifest = json.loads((PACKAGES / package_id / "dbbasic-package.json").read_text())
    sources = {entry["id"]: PACKAGES / package_id / entry["path"]
               for entry in manifest.get("objects", [])}
    configured = os.environ.get("DBBASIC_OVERRIDES_DIR")
    if configured:
        root = Path(configured)
        try:
            root.resolve().relative_to(ROOT)
            return  # an override root inside this repository is never written
        except ValueError:
            pass
    else:
        root = Path(data_dir).parent / "staged-check-objects"
        _CURRENT["monkeypatch"].setenv("DBBASIC_OVERRIDES_DIR", str(root))
    for object_id in sorted(wanted):
        relative = Path(*Path(sources[object_id].relative_to(PACKAGES / package_id)).parts[1:])
        destination = root / relative
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(sources[object_id].read_text())


# The e2e browser lane needs playwright, which the per-commit Tests
# environment deliberately does not install. Deselection via the marker is
# not enough: pytest still IMPORTS a module to collect it, and an import
# error fails the whole run. Where the dependency is absent, the lane
# should be invisible, not broken.
try:
    import playwright  # noqa: F401
except ImportError:
    collect_ignore_glob = ["e2e/*"]
