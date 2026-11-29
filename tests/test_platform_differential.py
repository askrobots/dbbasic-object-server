"""The platform answers every request the way a baseline commit answered it.

Run deliberately (it installs every package twice and takes a few minutes):

    pytest -m conformance tests/test_platform_differential.py

`tests/differential_driver.py` plays one long scripted session through the
real ASGI app: the requests the request profiler issues, the error paths, and
then a run of changes to what is on disk (schemas, the policy, object files,
records files, a package), each made the instant after the requests that
would warm a cache, through the API and by hand, with the same probe requests
repeated after every change. This test plays that session twice, against the
root modules of a baseline commit (extracted with `git archive`) and against
the working tree, with the current `packages/` in both, and compares status,
headers and body of every response.

It exists for changes that are meant to change no behaviour, the caches added
after `scripts/bench/experiments/profile_requests_results.md` being the first.
The baseline re-read everything on every request, so it is the oracle for
"this cache is never stale". A change that is MEANT to alter a response makes
this fail by design: move the baseline with DBBASIC_DIFFERENTIAL_BASELINE (any
commit-ish) to the last commit before the change under test.

What is not compared, and why: the wall-clock time of the run. That is every
instant in a response (INSTANT), the `_rev` content hash of a row that itself
holds an instant (_volatile_revs; the `_rev` of every other row is compared),
and the byte size of the compressed backup a package install takes, whose
contents hold instants (BACKUP_BYTES). Nothing else is masked, and that list
was measured, not guessed: it is exactly what differs when the baseline is
recorded twice (3 kinds of difference in 46 of 2,145 responses). Generated ids ARE
compared: the driver makes os.urandom deterministic, one stream per request
(keyed by its label), so both runs mint the same ids for the same request
even when an earlier request was answered differently.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.conformance

ROOT = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().parent / "differential_driver.py"
BASELINE_ENV = "DBBASIC_DIFFERENTIAL_BASELINE"
DEFAULT_BASELINE = "c145348"

# An instant: ISO-8601 with or without fraction and zone, or the compact
# form backup file names use (20261129T040600910545Z). Each thing masked is a
# place a real difference could hide, so this stays as short as two runs of
# the SAME tree allow.
INSTANT = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?|\b\d{8}T\d{6,}Z\b"
)
REV = re.compile(r"[0-9a-f]{64}")
BACKUP_BYTES = re.compile(r'("format_version": \d+, "created_at": "[^"]*", "files": \d+, "bytes": )\d+')


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True)


def _extract_baseline(ref: str, dest: Path) -> None:
    listing = _git("ls-tree", "--name-only", ref)
    if listing.returncode != 0:
        pytest.skip(f"baseline {ref!r} is not in this checkout ({BASELINE_ENV} selects another)")
    names = [name for name in listing.stdout.decode().split("\n") if name.endswith(".py")]
    archive = _git("archive", "--format=tar", ref, "--", *names)
    assert archive.returncode == 0, archive.stderr.decode()
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")


def _record(tree: Path, work: Path, out: Path) -> list[list]:
    """One session against `tree`. `work` is the same path for both runs so
    a path that reaches a response is the same text in both."""
    env = dict(os.environ, PYTHONHASHSEED="0")
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(DRIVER), "--tree", str(tree), "--packages", str(ROOT / "packages"),
         "--work", str(work), "--out", str(out), "--set", "full"],
        cwd=work.parent, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-6000:]
    return json.loads(out.read_text())


def _holds_instant(row: object) -> bool:
    return isinstance(row, dict) and any(isinstance(v, str) and INSTANT.search(v) for v in row.values())


def _volatile_revs(body: str) -> set[str]:
    """The `_rev` hashes in this response that belong to a row holding an
    instant. A rev is a hash of the row, so it moves with the clock exactly
    when the row does; every other rev stays in the comparison."""
    try:
        payload = json.loads(body)
    except ValueError:
        return set()
    if not isinstance(payload, dict):
        return set()
    found: set[str] = set()
    rev = payload.get("_rev")
    if isinstance(rev, str) and REV.fullmatch(rev) and _holds_instant(payload.get("record")):
        found.add(rev)
    revs, rows = payload.get("revs"), payload.get("records")
    if isinstance(revs, dict) and isinstance(rows, list):
        for row in rows:
            rev = revs.get(row.get("id")) if isinstance(row, dict) else None
            if isinstance(rev, str) and REV.fullmatch(rev) and _holds_instant(row):
                found.add(rev)
    return found


def _normalise(text: str, tree: Path) -> str:
    for rev in _volatile_revs(text):
        text = text.replace(rev, "<rev of a row holding an instant>")
    text = BACKUP_BYTES.sub(r"\1<size of a compressed archive>", text)
    return INSTANT.sub("<instant>", text.replace(str(tree), "<tree>"))


def _comparable(entry: list, tree: Path) -> tuple:
    label, status, headers, body = entry
    return (
        label,
        status,
        tuple((name, _normalise(value, tree)) for name, value in headers),
        _normalise(body, tree),
    )


def compare(old: list[list], new: list[list], old_tree: Path, new_tree: Path) -> list[str]:
    """Human-readable differences between two recordings, [] when none."""
    problems: list[str] = []
    if [e[0] for e in old] != [e[0] for e in new]:
        problems.append(f"the two sessions issued different requests ({len(old)} vs {len(new)})")
    for before, after in zip(old, new):
        a, b = _comparable(before, old_tree), _comparable(after, new_tree)
        if a == b:
            continue
        what = []
        if a[1] != b[1]:
            what.append(f"status {a[1]} -> {b[1]}")
        if a[2] != b[2]:
            what.append(f"headers {sorted(set(a[2]) ^ set(b[2]))}")
        if a[3] != b[3]:
            at = next((i for i, (x, y) in enumerate(zip(a[3], b[3])) if x != y), min(len(a[3]), len(b[3])))
            what.append(f"body at {at}: {a[3][max(0, at - 60):at + 100]!r} -> {b[3][max(0, at - 60):at + 100]!r}")
        problems.append(f"{a[0]}: " + "; ".join(what))
    return problems


def test_every_response_matches_the_baseline_tree(tmp_path):
    """Byte-identical status, headers and body for ~2,400 requests, across
    every on-disk change a cache could miss. A difference is either a stale
    cache or an unintended behaviour change; both are bugs here."""
    ref = os.environ.get(BASELINE_ENV, DEFAULT_BASELINE)
    baseline_tree = tmp_path / "baseline"
    _extract_baseline(ref, baseline_tree)
    work = tmp_path / "work"

    old = _record(baseline_tree, work, tmp_path / "old.json")
    import shutil

    shutil.rmtree(work)
    new = _record(ROOT, work, tmp_path / "new.json")

    assert len(old) > 2000, "the session did not run to the end"
    statuses = {entry[1] for entry in old}
    assert {200, 201, 400, 401, 403, 404, 500} <= statuses, statuses

    problems = compare(old, new, baseline_tree, ROOT)
    assert not problems, f"{len(problems)} of {len(old)} responses differ from {ref}:\n" + "\n".join(problems[:25])
