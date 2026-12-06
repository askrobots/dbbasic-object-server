"""The platform answers every request the way a baseline commit answered it.

Run deliberately (it installs every package twice and takes a few minutes):

    pytest -m conformance tests/test_platform_differential.py

`tests/differential_driver.py` plays one long scripted session through the
real ASGI app: the requests the request profiler issues, the error paths, and
then a run of changes to what is on disk (schemas, the policy, object files,
records files, a package), each made the instant after the requests that
would warm a cache, through the API and by hand, with the same probe requests
repeated after every change. This test plays that session twice, against a
baseline commit (extracted with `git archive`) and against the working tree,
and compares status, headers and body of every response. The baseline side
installs the baseline's own `packages/` by default, so the comparison is of
the whole platform before and after; with
DBBASIC_DIFFERENTIAL_BASELINE_PACKAGES=current it installs the working
tree's packages on the baseline's root modules instead, which isolates a
change to the root modules (see DEFAULT_BASELINE_PACKAGES).

It exists for changes that are meant to change no behaviour, the caches added
after `scripts/bench/experiments/profile_requests_results.md` being the first.
The baseline re-read everything on every request, so it is the oracle for
"this cache is never stale". A change that is MEANT to alter a response makes
this fail by design: move the baseline with DBBASIC_DIFFERENTIAL_BASELINE (any
commit-ish) to the last commit before the change under test -- or, when the
baseline must stay where it is (it is the oracle for the caches), state that
response's exact old and new answer in INTENDED below, and nothing else.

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
# Was c145348 (before the caches), which proved every cache against a tree that
# re-read everything; it passed against that baseline up to ba041f3. From
# 504814f, package manifests may declare attention counts (collection + where),
# which c145348's package loader refuses, so the session cannot install there.
# 504814f is the first tree that loads today's packages. From the commit after
# 143d5c1, app-shipping reads its stuck-parcel threshold from a setting
# (older_than_days {"setting", "default"}) and app-mail-sync's detail is a
# fixed sentence, both of which 504814f's loader refuses; 143d5c1 added them,
# and against 504814f it differed in none of its 2,290 responses.
# Moved to 3cc9672 after three intended behaviour changes landed together:
# a create without owner_id is now stamped with the caller (was 403), and
# installing app-nav registers nav entries / attention sources of packages
# installed before it (25 responses changed, all from those two; recorded in
# the commit messages of db9b96c and 4992704). 143d5c1 passed up to 9f84876.
# Moved to 21ae8b6 (on the public main branch) after the permission-enforcement
# series. Against 3cc9672 the session differed in 102 of 2,276 responses, every
# one from a change whose commit message says it was meant (CHANGELOG: "A server
# asked to enforce permissions could quietly stop enforcing them", 2026-12-02):
#   - 66: /permissions/status and /identity gained fields (permissions.mode,
#     ae847aa; identity_source_configured / identity_source_refused, 31c2b9c;
#     the unready-override warning now says it does nothing, c7a7372; the
#     readiness blockers when the policy file is gone, 0b75c1c);
#   - 6: a record asked for by id that the caller may not read answers 404
#     like a missing one, was 403 (193e698);
#   - 27: while the policy file is invalid, everyone but the admin token gets
#     503 permission_policy_unavailable (was 500, 67849ee), and the admin
#     token's own requests answer or report the problem instead of crashing
#     (1faa042; its audit rows now carry the admin decision);
#   - 2: a policy file that is removed denies non-admins (was: served every
#     record), 0b75c1c;
#   - 1: search over a broken schema file answers 503 (was an uncaught
#     ValueError), 41d01ff.
# On fix/gremlin-1205 the session differs from 21ae8b6 in 34 of 2,276
# responses, all intended: 32 GET /permissions/status (cross-rule and schema
# warnings, an empty "findings" list, 842e4ec), 1 GET /permissions/policy as a
# signed-in non-admin (the 401 now says why, bb76e47), 1 PUT /schemas (the
# message says what was saved, bb76e47, 6833f5b).
#
# Moved to eaf4256 (the main branch the require work starts from), with the
# baseline's OWN packages/, on 2026-12-06. The require series (46e1786..
# 12ccb63) changed packages/ as well as the root modules: every package
# object now asks object_access.Access to fence its reads (fenced,
# refuse_if_fenced, row_check, ...). Today's packages on 21ae8b6's root
# modules therefore answered 500 (AttributeError) at every such object (310
# of 2,276 responses), which compared nothing. The claim this lane must hold
# for that series is "with no require rule, every response is the one main
# gave", and main is root modules AND packages together, so the baseline side
# now installs the packages of the baseline commit (BASELINE_PACKAGES).
# Keeping 21ae8b6 with its own packages would compare 405 more commits of
# main that this lane already passed; eaf4256 is the last commit before the
# change under test, as this header asks. The remaining differences are the
# new permission summary fields, listed in INTENDED_EDITS_EVERY_STEP.
DEFAULT_BASELINE = "eaf4256"
# Which packages/ the baseline side installs: "own" (the baseline commit's,
# extracted with it) or "current" (the working tree's, as every baseline
# before eaf4256 was run: right for root-module-only changes such as the
# caches, whose packages did not change). DBBASIC_DIFFERENTIAL_BASELINE_PACKAGES
# overrides it.
BASELINE_PACKAGES_ENV = "DBBASIC_DIFFERENTIAL_BASELINE_PACKAGES"
DEFAULT_BASELINE_PACKAGES = "own"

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


def _extract_baseline(ref: str, dest: Path, *, own_packages: bool) -> None:
    listing = _git("ls-tree", "--name-only", ref)
    if listing.returncode != 0:
        pytest.skip(f"baseline {ref!r} is not in this checkout ({BASELINE_ENV} selects another)")
    names = [name for name in listing.stdout.decode().split("\n") if name.endswith(".py")]
    if own_packages:
        names.append("packages")
    archive = _git("archive", "--format=tar", ref, "--", *names)
    assert archive.returncode == 0, archive.stderr.decode()
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")
    if own_packages:
        # The baseline's packages import only the baseline's modules: the
        # baseline runs exactly as that commit did, nothing supplied.
        return
    # Both runs install TODAY's packages, and a package may import a root
    # module the baseline commit did not have yet (object_corrections, which
    # app-orders' and app-invoices' line checks import). Without it the
    # baseline answers every such write 503 "check could not be loaded" and
    # the whole session diverges from there. A module the baseline lacks
    # cannot be the code under comparison, so it is supplied as it is today;
    # every module the baseline DID have is still the baseline's own.
    for module in sorted(ROOT.glob("*.py")):
        if not (dest / module.name).exists():
            (dest / module.name).write_bytes(module.read_bytes())


def _record(tree: Path, work: Path, out: Path, packages: Path) -> list[list]:
    """One session against `tree`, installing `packages`. `work` is the same
    path for both runs so a path that reaches a response is the same text in
    both (each tree's own path is normalised to <tree>)."""
    env = dict(os.environ, PYTHONHASHSEED="0")
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(DRIVER), "--tree", str(tree), "--packages", str(packages),
         "--work", str(work), "--out", str(out), "--set", "full"],
        cwd=work.parent, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-6000:]
    return json.loads(out.read_text())


def _volatile_revs(body: str) -> set[str]:
    """Every `_rev` in this response. A rev a client is given is a keyed
    hash under a secret each box makes for itself (so it cannot be used to
    test guesses of a hidden field), which means the two trees can never
    agree on one: the comparison is of everything else. That a rev moves
    when its row does, and only then, is held by tests/test_rev_oracle.py
    and the If-Match steps of this session, which send back the rev each
    tree handed out."""
    try:
        payload = json.loads(body)
    except ValueError:
        return set()
    if not isinstance(payload, dict):
        return set()
    found: set[str] = set()
    rev = payload.get("_rev")
    if isinstance(rev, str) and REV.fullmatch(rev):
        found.add(rev)
    revs = payload.get("revs")
    if isinstance(revs, dict):
        found.update(v for v in revs.values() if isinstance(v, str) and REV.fullmatch(v))
    return found


def _normalise(text: str, tree: Path) -> str:
    for rev in _volatile_revs(text):
        text = text.replace(rev, "<rev: keyed per box>")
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


# Responses this tree answers differently from the baseline ON PURPOSE, each
# stated exactly: (status before, status after, body before, body after),
# compared after _normalise. A response listed here may also match the
# baseline unchanged (a baseline moved past the change); any other difference
# in it, or in any response not listed, still fails.
#
# m06 (a schema file that is not JSON sits in <data>/schemas/): a write to a
# collection another schema could roll up used to land and then be answered
# 400 with the broken file's error, because the post-write lookup of rollup
# parents raised it. It is now answered as written, and the order's rollup is
# refreshed by the write instead of staying stale until m07's line. The probe
# note that is now created also gets its update and delete (INTENDED_EXTRA).
#
# m31b (a second user files a note under the first user's project before it
# is shared with them): notes.project_id now declares relation.requires read
# (docs/permissions-model.md, "Pointing at a record you may not act on"), so
# u2 may not file a note under a project u2 cannot see. It is answered
# exactly like a missing project, and so it is absent from u2's list after
# the share; the note filed AFTER the share still lands.
#
# err collections as user (a signed-in non-admin asks GET /collections):
# it was 401 "Unauthorized", which reads as "sign in"; the caller is signed
# in and the route is the operator's, so it is 403 saying so (snoop F4).
_M06 = "m06 schema file broken/"
_M31B = "m31b other user "
_M31B_PROJECT = "6cd67bd8-0bc8-4a13-ac29-893061a5361b"
_M31B_NOTE = "e60e1fe2-e969-44b1-b504-929e5a718bb2"
_SCHEMA_ERROR = '{"status": "error", "error": "Schema file contains invalid JSON: scratch_things"}'
INTENDED: dict[str, tuple[int, int, str, str]] = {
    _M06 + "create :: POST /collections/notes/records": (
        400, 201, _SCHEMA_ERROR,
        '{"status": "ok", "collection": "notes", "record": {"id": "5a446b0a-2b2f-49ea-8030-b2001a6b8c8a", '
        '"content": "probe m06 schema file broken", "project_id": "p1_0", "is_public": "false", '
        '"owner_id": "u1", "created_at": "<instant>", "zz": "", "diff_flag": "", "diff_flug": ""}}'),
    _M06 + "orderline-create :: POST /collections/order_lines/records": (
        400, 201, _SCHEMA_ERROR,
        '{"status": "ok", "collection": "order_lines", "record": {"id": "efdcf2ac-f1e5-4585-b72f-b00badb7b4d1", '
        '"order_id": "o1_0", "product_id": "", "description": "m06 schema file broken", "quantity": "2", '
        '"unit_price_cents": "500", "line_note": "", "modifier_cents": "0", "backordered": "false", '
        '"discount_bps": "", "line_discount_cents": "", "line_total_cents": "0", "tax_rate_bps": "", '
        '"line_tax_cents": "0", "owner_id": "u1", "created_at": "<instant>"}}'),
    _M31B + "note in the new project :: POST /collections/notes/records": (
        201, 400,
        '{"status": "ok", "collection": "notes", "record": {"id": "' + _M31B_NOTE + '", '
        '"content": "not mine", "project_id": "' + _M31B_PROJECT + '", "is_public": "false", '
        '"owner_id": "u2", "created_at": "<instant>", "zz": "", "diff_flag": "", "diff_flug": ""}}',
        '{"status": "error", "error": "Record field \'project_id\' references a missing record: '
        'projects/' + _M31B_PROJECT + '"}'),
    "err collections as user :: GET /collections": (
        401, 403,
        '{"status": "error", "error": "Unauthorized"}',
        '{"status": "error", "error": "Collection listing is operator-only: it needs '
        'DBBASIC_ADMIN_TOKEN or an admin session."}'),
}
# Same status; the body differs only by these replacements (old -> new, and
# optionally how many times old occurs; default exactly once).
#
# m28 (a package install takes a restore-point backup): the archive now also
# carries permissions/policy.json and identity/users.tsv + accounts.tsv
# (docs/http-api-contract.md "Backups"), so the restore point holds three
# more files. Stated as "three more", not as two absolute counts: the
# archive also holds every shipped package's files, so the absolute number
# moves whenever a package is added (435 when this was written, 468 once
# app-exchange and app-bills shipped), and pinning it made the replay fail on
# a change it was never about.
BACKUP_FILES = re.compile(r'"files": (\d+),')


def _three_more_backup_files(body: str) -> str | None:
    """The baseline body with each backup file count raised by three, or
    None unless the count appears exactly three times (once per place the
    answer names the backup)."""
    if len(BACKUP_FILES.findall(body)) != 3:
        return None
    return BACKUP_FILES.sub(lambda m: f'"files": {int(m.group(1)) + 3},', body)


INTENDED_EDITS: dict[str, list[tuple]] = {
    "m28 install package :: POST /packages/hello-world/install": [
        (_three_more_backup_files,),  # the backup, named three times in the answer
    ],
    _M06 + "order-after :: GET /collections/orders/records/o1_0": [
        ('"subtotal_cents": "10000"', '"subtotal_cents": "11000"'),
        ('"total_cents": "10000"', '"total_cents": "11000"'),
    ],  # its _rev moves too; the row holds an instant, so the rev is masked
    _M31B + "list after the share :: GET /collections/notes/records?limit=500": [
        ('{"id": "' + _M31B_NOTE + '", "content": "not mine", "project_id": "' + _M31B_PROJECT + '", '
         '"is_public": "false", "owner_id": "u2", "created_at": "<instant>", "zz": "", '
         '"diff_flag": "", "diff_flug": ""}, ', ''),
        ('"count": 36, "total": 36', '"count": 35, "total": 35'),
        (', "' + _M31B_NOTE + '": "<rev: keyed per box>"', ''),
    ],
}
COLLECTIONS_COUNT_AT_END = re.compile(r'\}\], "count": (\d+)\}$')


def _collections_gain_user_objects(body: str) -> str | None:
    """The baseline /collections body with the per-owner summary of user
    objects added after `count`; this session has no user objects, so the
    list is empty. None unless the body ends with the collection count."""
    if COLLECTIONS_COUNT_AT_END.search(body) is None:
        return None
    return COLLECTIONS_COUNT_AT_END.sub(
        lambda m: '}], "count": ' + m.group(1) + ', "user_objects": []}', body)


# The same edit at every step that issues the request (label suffix).
INTENDED_EDITS_EVERY_STEP: dict[str, list[tuple]] = {
    # GET /collections summarises user objects (u_<id>_<name>) per owner
    # under "user_objects" instead of counting them inside the collection
    # their name spells (docs/http-api-contract.md "Collections").
    "/collections :: GET /collections": [
        (_collections_gain_user_objects,),
    ],
    # /permissions/status lists the stored policy's mistakes; this session's
    # policies have none (the policy-strict-save change).
    "/permissions-status :: GET /permissions/status": [
        ('"temporary_rules": 0}', '"temporary_rules": 0, "findings": []}'),
    ],
}
# Requests only this tree's session issues (the driver follows a 201 probe
# create with an update and a delete), and the status each must have.
_PROBE_NOTE = "/collections/notes/records/5a446b0a-2b2f-49ea-8030-b2001a6b8c8a"
INTENDED_EXTRA: dict[str, int] = {
    _M06 + "update :: PUT " + _PROBE_NOTE: 200,
    _M06 + "delete :: DELETE " + _PROBE_NOTE: 200,
}


# A role-based refusal now says which action and resource were checked
# (policy-warnings change, docs/permissions-model.md): the same 403 and the
# same body, but for "no matching role rule" followed by " for <action> on
# collection <name>" (or "on object <id>"). Intended at EVERY request that
# gets that refusal, so it is a rule on the text, not a list of requests.
_REFUSAL_OLD = 'no matching role rule"'
_REFUSAL_NEW = re.compile(r'no matching role rule for [a-z]+ on (?:collection|object) [^"]*"')


def _refusal_names_what_was_checked(a: tuple, b: tuple) -> bool:
    """b is a (baseline) with each bare refusal (an error body, or an audit
    row's reason) now naming action and resource."""
    return (a[1] == b[1] and _REFUSAL_OLD in a[3]
            and _REFUSAL_NEW.sub(_REFUSAL_OLD, b[3]) == a[3])


# GET /permissions/status lists warnings (kind "warning") among
# policy.findings (policy-warnings change, docs/permissions-model.md). The
# session's policies hold a broad write and a rule for a collection that does
# not exist (loose_coll, ghost_coll), so from m00b on there are some. Intended
# at every step: the same answer once the warnings are taken out of the list
# and the new "schemas" warnings section (842e4ec) is taken out of the answer.
def _status_gains_warnings(a: tuple, b: tuple) -> bool:
    if not a[0].endswith("permissions-status :: GET /permissions/status") or a[1] != b[1]:
        return False
    try:
        old, new = json.loads(a[3]), json.loads(b[3])
        findings = new["policy"]["findings"]
    except (ValueError, KeyError, TypeError):
        return False
    kept = [f for f in findings if f.get("kind") != "warning"]
    if any(f.get("serious") or f.get("kind") != "warning" for f in findings if f not in kept):
        return False
    new["policy"]["findings"] = kept
    if "findings" not in old["policy"] and not kept:
        del new["policy"]["findings"]  # the baseline predates the key itself (see below)
    # The schema checks (842e4ec) add a top-level "schemas" section holding
    # only warnings and/or findings, every entry kind "warning" and not
    # serious; anything else in it, or a baseline that had one, is a difference.
    extra = new.pop("schemas", None) if "schemas" not in old else None
    if extra is not None:
        if (not isinstance(extra, dict) or not set(extra) <= {"warnings", "findings"}
                or not all(isinstance(v, list) and all(
                    isinstance(w, dict) and w.get("kind") == "warning" and not w.get("serious")
                    for w in v) for v in extra.values())):
            return False
    return new == old


# A saved policy's answer carries "warnings" (the same warnings, kind
# "warning"): the same answer with that key taken out.
def _save_answer_gains_warnings(a: tuple, b: tuple) -> bool:
    if not a[0].endswith(":: PUT /permissions/policy") or a[1] != b[1]:
        return False
    try:
        old, new = json.loads(a[3]), json.loads(b[3])
        warnings = new.pop("warnings")
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return (all(w.get("kind") == "warning" and not w.get("serious") for w in warnings)
            and "warnings" not in old and new == old)


# GET /permissions/policy as a signed-in non-admin is still 401, but the text
# says why (bb76e47): "Unauthorized" becomes "Unauthorized: The permissions
# policy ... the operator (admin) token ...". Only that error text may change.
def _policy_refusal_gives_reason(a: tuple, b: tuple) -> bool:
    if not a[0].endswith(":: GET /permissions/policy") or a[1] != 401 or b[1] != 401:
        return False
    try:
        old, new = json.loads(a[3]), json.loads(b[3])
        text = new.pop("error")
        return (old.pop("error") == "Unauthorized" and old == new
                and text.startswith("Unauthorized: ") and "the operator (admin) token" in text)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


# PUT /schemas/<name> says what it saved (bb76e47, 6833f5b): "Schema updated
# to version N" becomes "Schema saved as history entry N; the schema's own
# version field is M". Only the message may change, between those two shapes,
# and the answer may carry "warnings" (kind "warning", not serious; 842e4ec).
_SCHEMA_MSG_OLD = re.compile(r"Schema updated to version \d+")
_SCHEMA_MSG_NEW = re.compile(r"Schema saved as history entry \d+; the schema's own version field is \d+")


def _schema_put_message_says_more(a: tuple, b: tuple) -> bool:
    if ":: PUT /schemas/" not in a[0] or a[1] != b[1]:
        return False
    try:
        old, new = json.loads(a[3]), json.loads(b[3])
        before, after = old.pop("message"), new.pop("message")
        warnings = new.pop("warnings", [])
        if "warnings" in old or not all(
                w.get("kind") == "warning" and not w.get("serious") for w in warnings):
            return False
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return (_SCHEMA_MSG_OLD.fullmatch(before) is not None
            and _SCHEMA_MSG_NEW.fullmatch(after) is not None and old == new)


# The require series (46e1786, 71e1752) added two fields to every permission
# summary: "combining" (how the policy's rules combine; "legacy" is the only
# mode) and a count of require rules beside the allow and deny counts. In
# GET /collections and GET /collections/<name> each collection's "permission"
# gains "combining" and "require_count"; in GET /permissions/status "policy"
# gains "combining" and "require_rules". This session holds no require rule,
# so every count must be 0, and "combining" must be "legacy" (null only where
# the policy cannot be read and "access_mode" beside it is null too).
# Anything else in those answers is still compared. Found against eaf4256 in
# 125 of 2,276 responses (31 each of the three collection routes, 32 status).
_REQUIRE_FIELDS = {"permission": "require_count", "policy": "require_rules"}
_SUMMARY_ROUTE = re.compile(r":: GET /(?:collections(?:/[A-Za-z0-9_]+)?|permissions/status)$")


def _without_require_fields(value, old, parent: str = ""):
    """value (the new answer) with the require series' summary fields taken
    out where old lacks them, or None when one holds anything but the
    no-require-rule value."""
    if isinstance(value, dict) and isinstance(old, dict):
        out = {}
        for key, item in value.items():
            if key not in old and parent in _REQUIRE_FIELDS:
                if key == "combining" and (item == "legacy" or (
                        item is None and value.get("access_mode") is None)):
                    continue
                if key == _REQUIRE_FIELDS[parent] and item == 0:
                    continue
                return None
            if key in old:
                item = _without_require_fields(item, old[key], key)
                if item is None and value[key] is not None:
                    return None
            out[key] = item
        return out
    if isinstance(value, list) and isinstance(old, list) and len(value) == len(old):
        items = [_without_require_fields(x, y, parent) for x, y in zip(value, old)]
        if any(item is None and x is not None for item, x in zip(items, value)):
            return None
        return items
    return value


def _summaries_gain_require_fields(a: tuple, b: tuple) -> tuple | None:
    """b with the require series' summary fields taken out, when that is the
    only way it differs in them; None when it does not apply."""
    if not _SUMMARY_ROUTE.search(a[0]) or a[1] != b[1]:
        return None
    try:
        old, new = json.loads(a[3]), json.loads(b[3])
    except ValueError:
        return None
    stripped = _without_require_fields(new, old)
    if stripped is None or stripped == new:
        return None
    return (b[0], b[1], b[2], json.dumps(stripped))


# The owner's money-rule decisions B3 (2026-12-06, CHANGELOG) changed what the
# session's packages declare, and so these answers, each intended:
#   - invoices v15 gains raised_by (read only): an invoice row reads
#     "raised_by": "" after its owner_id, and GET /schemas lists invoices at
#     version 16 (v16 makes seven fields staff-edit, no new field) with 39
#     fields (was 14 and 38);
#   - contacts v9 gains linked_user_id (the B3 security review): a contact
#     row reads "linked_user_id": "" before its owner_id, and GET /schemas
#     lists contacts at version 9 with 15 fields (was 8 and 14);
#   - app-invoices and app-payments give role:owner create on
#     invoice_credits and on refunds: the policy listing (GET and PUT
#     /permissions/policy) holds those two rules, /permissions/status counts
#     two more rules and two more allows (and each finding or save warning
#     about a rule the operator added names an index two further on), and
#     GET /collections counts one more rule and allow on each of those two
#     collections;
#   - app-counter's execute rules for action_counter_void (cashier) and
#     action_counter_correct (every staff role) say who may now give money
#     back: their reasons in the policy listing changed (_B3_REASONS) and
#     nothing else about them.
# Found against 9d619808 in 127 of 2,276 responses (31 policy, 30 schemas,
# 30 status, 30 collections, 4 invoice reads, 2 policy saves), and the same
# set against eaf4256 on top of the require fields above. The B3 security
# review's round adds 40 more against eaf4256 (8 contact record answers, 30
# schema listings and 2 status answers whose policy names none of the roles
# the new staff-edit fields give edit to: _is_b3_field_warning). The answer
# is compared with those additions taken back out, once; everything else
# must match. Each addition is matched exactly (LOW 4 of that review):
# test_the_b3_additions_are_intended_only_exactly_as_shipped.
_B3_RULE_COLLECTIONS = {"invoice_credits": "app-invoices", "refunds": "app-payments"}
_B3_REASONS = {
    "taking an item off the sale in hand is till work: a cashier voids with a reason code, and the void changes the order and its invoice together. Only a SAME-SALE correction is a cashier's (nothing paid, rung up today); with enforcement on, a void of any other unpaid sale needs a role that may create invoice_credits, i.e. a manager (the owner's decision B3b, app-counter 0.10.0). After payment the action refuses and a correction is the only route":
        "taking an item off an UNPAID sale is till work: a cashier voids with a reason code, and the void changes the order and its invoice together. After payment the action refuses and a correction (with its approvals) is the only route",
    "correcting a paid sale by a line refund or credit note citing the item. With enforcement on, the action itself refuses anyone whose role may not create invoice_credits (and refunds, for a refund): a manager or the owner (the owner's decision B3b, app-counter 0.10.0); this grant only lets the others reach that answer. Unenforced, a cashier corrects up to the store threshold and above it with a manager's approval, as before; the ledger's locked checks cap the amount and the quantity whoever asks":
        "correcting a paid sale by a line refund or credit note citing the item: a cashier up to the store threshold, above it with a manager's approval, which the action checks; the ledger's locked checks cap the amount and the quantity whoever asks",
}


def _b3_owner_rule(collection: str, package: str, reason: str) -> dict:
    return {"effect": "allow", "actions": ["create"], "principal": "role:owner",
            "row_filter": {}, "denied_fields": [], "reason": reason,
            "collection": collection, "package": package}


# The two rules exactly as the policy listing shows them: the same keys, the
# same values. A rule that differs in anything -- one more action, a
# row_filter, another principal, a key more or less -- is not these.
_B3_OWNER_RULES = (
    _b3_owner_rule("invoice_credits", "app-invoices", "crediting a bill is a manager's (the owner's decision B3b, 2026-12-06), and the owner sits above the manager (decision 5): app-counter's voids outside the sale in hand and its corrections ask for a role that may create invoice_credits before they apply a credit note, so the owner holds that create as a manager does. Create only (app-invoices 0.25.0)"),
    _b3_owner_rule("refunds", "app-payments", "giving money back is a manager's (the owner's decision B3b, 2026-12-06), and the owner sits above the manager (decision 5): app-counter's corrections ask for a role that may create refunds before they write one, so the owner holds that create as a manager does. Create only: what a manager may change on a refund stays the manager's (app-payments 0.16.0)"),
)

# The most rules the replay's session adds by hand at once (it holds 3 at
# m09/m11/m12: rules_count 456 with findings at 453..455). A finding the
# status answer shifts must be about one of those, at the tail of the policy.
_OPERATOR_TAIL = 3


# The fields the B3 security review made staff-edit (invoices v16) and the
# new staff-edit link (contacts v9). Their permissions name role:manager,
# role:owner and role:admin, so a status answer whose policy names none of
# those roles (a broken or missing policy file) warns about each of them,
# as it already warned about the fields that were staff-edit before.
_B3_STAFF_FIELDS = {
    "invoices": {"number", "notes", "customer_id", "customer_name", "customer_email",
                 "customer_address", "payment_link"},
    "contacts": {"linked_user_id"},
}


def _is_b3_field_warning(item, label: str) -> bool:
    return (label.endswith(":: GET /permissions/status") and isinstance(item, dict)
            and item.get("key") == "permissions"
            and item.get("field") in _B3_STAFF_FIELDS.get(item.get("collection"), ())
            and str(item.get("message") or "").startswith(f"field '{item.get('field')}' gives 'edit' to the role "))


def _is_b3_owner_rule(rule) -> bool:
    return isinstance(rule, dict) and any(rule == wanted for wanted in _B3_OWNER_RULES)


def _b3_shift_for(new, label: str):
    """(shift, counts): which findings name an index two further on because
    the two B3 rules sit before them, and whether the status counts carry
    them. Only for an answer that shows the B3 rules are there:

    - PUT /permissions/policy lists the policy it saved: both rules must be
      in it, exactly, and a shifted warning must be about a rule after both
      of them that no package declared (an operator's rule);
    - GET /permissions/status lists no rules, only counts and the collections
      the policy names: both collections must be named, and a shifted
      finding must be about one of the last _OPERATOR_TAIL rules, where the
      rules added by hand sit.
    """
    policy = new.get("policy") if isinstance(new, dict) else None
    if not isinstance(policy, dict):
        return (lambda finding: False), False
    if label.endswith(":: PUT /permissions/policy") and isinstance(policy.get("rules"), list):
        rules = policy["rules"]
        where = [index for index, rule in enumerate(rules) if _is_b3_owner_rule(rule)]
        if sorted(rule["collection"] for rule in (rules[i] for i in where)) != \
                ["invoice_credits", "refunds"]:
            return (lambda finding: False), False
        last = max(where)

        def after_both(finding):
            index = finding["index"]
            return (last < index < len(rules) and isinstance(rules[index], dict)
                    and rules[index].get("package") is None)
        return after_both, False
    if label.endswith(":: GET /permissions/status") and isinstance(policy.get("rules_count"), int) \
            and isinstance(policy.get("allow_rules"), int) \
            and {"invoice_credits", "refunds"} <= set(policy.get("collections") or ()):
        count = policy["rules_count"]
        return (lambda finding: count - _OPERATOR_TAIL <= finding["index"] < count), True
    return (lambda finding: False), False


def _without_b3(value, label: str, shift=None, counts: bool = False, top: bool = True):
    """value (a new answer) with the B3 additions taken back out."""
    if top:
        shift, counts = _b3_shift_for(value, label)
    if isinstance(value, list):
        return [_without_b3(item, label, shift, False, False)
                for item in value
                if not _is_b3_owner_rule(item) and not _is_b3_field_warning(item, label)]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if (key == "raised_by" and item == "" and "owner_id" in value
                and "/collections/invoices/records" in label):
            continue
        if (key == "linked_user_id" and item == "" and "owner_id" in value
                and "/collections/contacts/records" in label):
            continue
        if key == "reason" and item in _B3_REASONS and "/permissions/policy" in label:
            item = _B3_REASONS[item]
        out[key] = _without_b3(item, label, shift, counts and key == "policy", False)
    if (out.get("name") == "invoices" and out.get("version") == 16
            and out.get("field_count") == 39 and ":: GET /schemas" in label):
        out["version"], out["field_count"] = 14, 38
    if (out.get("name") == "contacts" and out.get("version") == 9
            and out.get("field_count") == 15 and ":: GET /schemas" in label):
        out["version"], out["field_count"] = 8, 14
    permission = out.get("permission")
    if out.get("name") in _B3_RULE_COLLECTIONS and isinstance(permission, dict) \
            and ":: GET /collections" in label:
        permission = dict(permission)
        for key in ("rule_count", "allow_count"):
            if isinstance(permission.get(key), int):
                permission[key] -= 1
        out["permission"] = permission
    # A finding about a rule the operator added names its index in the
    # policy, which follows every package rule, so it sits two further on
    # (_b3_shift_for says which findings that is).
    if (isinstance(out.get("index"), int) and out.get("package") is None
            and "message" in out and shift(out)):
        out["index"] -= 2
    if counts and not top:      # the status answer's policy block, and only that
        out["rules_count"] -= 2
        out["allow_rules"] -= 2
    return out


def _b3_additions_taken_out(a: tuple, b: tuple) -> tuple | None:
    """b with the B3 additions taken out, or None when that changes nothing."""
    if a[1] != b[1]:
        return None
    try:
        new = json.loads(b[3])
    except ValueError:
        return None
    stripped = json.dumps(_without_b3(new, a[0]))
    if stripped == json.dumps(new):
        return None
    return (b[0], b[1], b[2], stripped)


def _intended(a: tuple, b: tuple, b3_taken_out: bool = False) -> bool:
    """Whether the difference between comparable entries a (baseline) and b
    is exactly one stated above. The B3 additions are taken out once."""
    label = a[0]
    if a[2] != b[2]:
        return False
    stripped = _summaries_gain_require_fields(a, b)
    if stripped is not None:
        # The rest of the answer must match, or be another stated difference.
        # Key order counts: compared as serialised, not as parsed values.
        if json.dumps(json.loads(a[3])) == stripped[3]:
            return True
        return _intended(a, stripped, b3_taken_out)
    b3 = None if b3_taken_out else _b3_additions_taken_out(a, b)
    if b3 is not None:
        try:
            if json.dumps(json.loads(a[3])) == b3[3]:
                return True
        except ValueError:
            return False
        return _intended(a, b3, b3_taken_out=True)
    if _refusal_names_what_was_checked(a, b) or _status_gains_warnings(a, b) \
            or _save_answer_gains_warnings(a, b) or _policy_refusal_gives_reason(a, b) \
            or _schema_put_message_says_more(a, b):
        return True
    if label in INTENDED:
        return (a[1], b[1], a[3], b[3]) == INTENDED[label]
    edits = INTENDED_EDITS.get(label)
    if edits is None:
        edits = next((e for suffix, e in INTENDED_EDITS_EVERY_STEP.items() if label.endswith(suffix)), None)
    if edits is not None:
        body = a[3]
        for edit in edits:
            if callable(edit[0]):
                body = edit[0](body)
                if body is None:
                    return False
                continue
            old_text, new_text, *times = edit
            if body.count(old_text) != (times[0] if times else 1):
                return False
            body = body.replace(old_text, new_text)
        return a[1] == b[1] and body == b[3]
    return False


def compare(old: list[list], new: list[list], old_tree: Path, new_tree: Path) -> list[str]:
    """Human-readable differences between two recordings, [] when none."""
    problems: list[str] = []
    old_labels = {e[0] for e in old}
    extra = [e for e in new if e[0] in INTENDED_EXTRA and e[0] not in old_labels]
    for entry in extra:
        if entry[1] != INTENDED_EXTRA[entry[0]]:
            problems.append(f"{entry[0]}: status {entry[1]}, expected {INTENDED_EXTRA[entry[0]]}")
    new = [e for e in new if e not in extra]
    if [e[0] for e in old] != [e[0] for e in new]:
        problems.append(f"the two sessions issued different requests ({len(old)} vs {len(new)})")
    for before, after in zip(old, new):
        a, b = _comparable(before, old_tree), _comparable(after, new_tree)
        if a == b or _intended(a, b):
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
    which = os.environ.get(BASELINE_PACKAGES_ENV, DEFAULT_BASELINE_PACKAGES)
    assert which in ("own", "current"), f"{BASELINE_PACKAGES_ENV}={which!r}: own or current"
    baseline_tree = tmp_path / "baseline"
    _extract_baseline(ref, baseline_tree, own_packages=which == "own")
    work = tmp_path / "work"

    old = _record(baseline_tree, work, tmp_path / "old.json",
                  baseline_tree / "packages" if which == "own" else ROOT / "packages")
    import shutil

    shutil.rmtree(work)
    new = _record(ROOT, work, tmp_path / "new.json", ROOT / "packages")

    assert len(old) > 2000, "the session did not run to the end"
    statuses = {entry[1] for entry in old}
    assert {200, 201, 400, 401, 403, 404, 500} <= statuses, statuses

    problems = compare(old, new, baseline_tree, ROOT)
    assert not problems, f"{len(problems)} of {len(old)} responses differ from {ref}:\n" + "\n".join(problems[:25])


def _summary_pair(old_permission: dict, new_permission: dict, route="GET /collections/notes"):
    label = f"m00 start/collection-notes :: {route}"
    old = (label, 200, (), json.dumps({"name": "notes", "permission": old_permission}))
    new = (label, 200, (), json.dumps({"name": "notes", "permission": new_permission}))
    return old, new


def test_the_require_summary_fields_are_intended_only_as_no_require_rule_values():
    """The INTENDED rule for 46e1786 / 71e1752 lets through exactly the new
    fields with the values a policy without require rules has."""
    before = {"access_mode": "role_based", "rule_count": 3, "allow_count": 3, "deny_count": 0}
    after = {"access_mode": "role_based", "combining": "legacy", "rule_count": 3,
             "allow_count": 3, "deny_count": 0, "require_count": 0}
    assert _intended(*_summary_pair(before, after))
    for wrong in ({"require_count": 1}, {"combining": "dron-1"}, {"combining": None},
                  {"rule_count": 4}, {"allow_count": 2}, {"something_else": 0}):
        assert not _intended(*_summary_pair(before, {**after, **wrong})), wrong
    reordered = {"rule_count": 3, "access_mode": "role_based", "combining": "legacy",
                 "allow_count": 3, "deny_count": 0, "require_count": 0}
    assert not _intended(*_summary_pair(before, reordered)), "the old keys' order is compared"
    assert not _intended(*_summary_pair(before, after, route="GET /collections/notes/records"))
    broken = {"access_mode": None, "rules_count": 0}
    status_old = ("m13 policy file broken/permissions-status :: GET /permissions/status", 200, (),
                  json.dumps({"policy": broken}))
    status_new = (status_old[0], 200, (), json.dumps({"policy": {
        "access_mode": None, "combining": None, "rules_count": 0}}))
    assert _intended(status_old, status_new), "null beside a null access_mode"
    status_bad = (status_old[0], 200, (), json.dumps({"policy": {
        "access_mode": None, "combining": None, "rules_count": 0, "require_rules": 2}}))
    assert not _intended(status_old, status_bad)


def test_the_b3_additions_are_intended_only_exactly_as_shipped():
    """The B3 rule takes out the two owner rules exactly as listed, shifts
    only the findings that sit after them, and lowers the status counts only
    when the answer shows the two rules' collections (the B3 security
    review, LOW 4). Every change below is a different policy and is caught."""
    def entry(label, body):
        return (label, 200, (), json.dumps(body))
    b3 = [dict(rule) for rule in _B3_OWNER_RULES]
    operator = {"effect": "allow", "actions": ["create"], "principal": "registered",
                "row_filter": {}, "denied_fields": [], "reason": "", "collection": "loose_coll"}

    def package(i):
        return {"effect": "allow", "actions": ["read"], "principal": "role:x", "row_filter": {},
                "denied_fields": [], "reason": f"r{i}", "collection": f"c{i}", "package": "p"}
    old_rules = [package(i) for i in range(5)] + [operator]
    new_rules = [package(0), b3[0], package(1), package(2), b3[1], package(3), package(4),
                 operator]

    def finding(index, message="registered may create in loose_coll"):
        return {"index": index, "package": None, "key": "", "message": message}

    listing = "s :: GET /permissions/policy"
    assert _intended(entry(listing, {"policy": {"rules": old_rules}}),
                     entry(listing, {"policy": {"rules": new_rules}}))
    for changed in (dict(b3[0], actions=["create", "update"]),
                    dict(b3[0], principal="role:cashier"),
                    dict(b3[0], row_filter={"owner_id": "$user_id"}),
                    dict(b3[0], when={"x": 1}),
                    {key: value for key, value in b3[0].items() if key != "denied_fields"}):
        rules = list(new_rules)
        rules[1] = changed
        assert not _intended(entry(listing, {"policy": {"rules": old_rules}}),
                             entry(listing, {"policy": {"rules": rules}})), changed

    status = "s :: GET /permissions/status"
    named = ["c0", "invoice_credits", "refunds"]

    def counts(rules, allows, findings, collections=named):
        return {"policy": {"rules_count": rules, "allow_rules": allows,
                           "collections": collections, "findings": findings}}
    assert _intended(entry(status, counts(6, 6, [finding(5)])),
                     entry(status, counts(8, 8, [finding(7)])))
    assert not _intended(entry(status, counts(6, 6, [])), entry(status, counts(6, 6, [])))
    assert not _intended(entry(status, counts(6, 6, [finding(5)], ["c0"])),
                         entry(status, counts(8, 8, [finding(7)], ["c0"])))
    assert not _intended(entry(status, counts(20, 20, [finding(2)])),
                         entry(status, counts(22, 22, [finding(4)]))), "a package rule's finding"
    assert not _intended(entry(status, {"findings": [finding(5, "rule 5")]}),
                         entry(status, {"findings": [finding(7, "rule 5")]}))

    save = "s :: PUT /permissions/policy"

    def saved(rules, warnings):
        return {"status": "ok", "policy": {"rules": rules}, "warnings": warnings}
    assert _intended(entry(save, saved(old_rules, [finding(5)])),
                     entry(save, saved(new_rules, [finding(7)])))
    assert not _intended(entry(save, saved(old_rules, [finding(3)])),
                         entry(save, saved(new_rules, [finding(5)]))), "onto a package rule"
    filtered = list(new_rules)
    filtered[1] = dict(b3[0], row_filter={"owner_id": "$user_id"})
    assert not _intended(entry(save, saved(old_rules, [finding(5)])),
                         entry(save, saved(filtered, [finding(7)])))
