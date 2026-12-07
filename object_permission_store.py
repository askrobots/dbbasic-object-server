"""File-backed permission policy storage."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # no fcntl (Windows): the in-process lock still serialises this process
    fcntl = None  # type: ignore[assignment]

import object_permissions
from object_versions import DEFAULT_DATA_DIR

PERMISSIONS_DIR = "permissions"
POLICY_FILE = "policy.json"
DEFAULT_POLICY = object_permissions.PermissionPolicy(access_mode="role_based")

# Parsed policies: {base_dir as the caller spelled it: (policy file path,
# stat signature, policy)}. See load_policy for what makes an entry usable.
# The last item is the fail-closed setting the entry was built under
# (DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS): an entry built under the other
# value is not used.
_POLICY_CACHE: dict[str, tuple[str, tuple[int, int, int, int, int], object_permissions.PermissionPolicy, bool]] = {}
_POLICY_CACHE_LOCK = threading.Lock()
_POLICY_CACHE_MAX_DIRS = 64
# A policy file changed more recently than this when it was read is not
# cached: a second write inside the filesystem's timestamp granularity would
# leave the same stat behind. The margin object_identity's session cache
# uses, comfortably above coarse (4-10 ms) granularities.
_POLICY_CACHE_RACY_NS = 50_000_000


def policy_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the permission policy file path."""
    root = Path(base_dir) / PERMISSIONS_DIR
    path = root / POLICY_FILE
    resolved_root = root.resolve(strict=False)
    resolved_path = path.resolve(strict=False)

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("Permission policy path escapes permissions directory") from exc

    return path


# ---------------------------------------------------------------------------
# One writer at a time (security review of A5: concurrent saves corrupted
# policy.json, reproduced).
#
# THE PROBLEM. save_policy wrote a fixed temp name (.policy.json.tmp) and
# renamed it into place with no lock. Two saves at once -- PUT /permissions/
# policy runs replace_policy in a worker thread since the combining switch
# report, and the package installer, a restore or the CLI may write from
# another process at any time -- truncated and renamed each other's temp
# file: one save failed with FileNotFoundError (a 500) and the file left
# behind could hold two payloads ("Extra data"), so every non-admin request
# got 503. The check-then-save was racy too: replace_policy's checks of the
# stored file (a widened rule kept, the combining report) could read a file
# another save was replacing, and an installer's load-modify-save could
# drop a rule a PUT had just saved.
#
# THE ANSWER. policy_write_lock: a process-wide lock (one per process,
# re-entrant for the thread holding it) and, where fcntl exists, an
# exclusive flock on .policy.json.lock beside the file, which serialises
# writers across processes. Every writer holds it across its whole
# read-check-write: replace_policy, save_policy, the installer's
# retractions and merge (object_packages), a restore that writes or prunes
# the file and the restore routes' diff-check-apply (object_backup,
# object_server). save_policy also writes a unique temp file (mkstemp in the
# same directory), fsyncs it and renames it, so even a writer that bypasses
# the lock cannot tear another's file. Readers take no lock: a rename is
# atomic, so a reader sees one whole file or the other.

_POLICY_WRITE_LOCK = threading.RLock()
_POLICY_LOCKS_HELD = threading.local()
POLICY_LOCK_FILE = ".policy.json.lock"


@contextmanager
def policy_write_lock(base_dir: Path | str = DEFAULT_DATA_DIR) -> Iterator[None]:
    """Hold the policy writers' lock for ``base_dir`` (see above).

    Re-entrant within one thread, so a writer that holds it may call
    another (replace_policy -> save_policy, a restore route -> the restore).
    Not re-entrant across processes: the flock is taken once, by the
    outermost holder in this process."""
    lock_path = policy_path(base_dir).with_name(POLICY_LOCK_FILE)
    key = str(lock_path.resolve(strict=False))
    with _POLICY_WRITE_LOCK:
        held: dict[str, int] = getattr(_POLICY_LOCKS_HELD, "depth", None) or {}
        _POLICY_LOCKS_HELD.depth = held
        if held.get(key):
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            held[key] = 1
            try:
                yield
            finally:
                held.pop(key, None)
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def holds_policy_write_lock(base_dir: Path | str = DEFAULT_DATA_DIR) -> bool:
    """Does the calling thread hold policy_write_lock for ``base_dir``?"""
    key = str(policy_path(base_dir).with_name(POLICY_LOCK_FILE).resolve(strict=False))
    return bool((getattr(_POLICY_LOCKS_HELD, "depth", None) or {}).get(key))


def _write_policy_file(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a unique temp file in the same
    directory, fsynced before the rename, so no other writer's temp file is
    ever this one's."""
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:  # the file keeps its mode; a new one gets what write_text gave it
            mode = os.stat(path).st_mode & 0o7777
        except OSError:
            mode = 0o644
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def load_policy(base_dir: Path | str = DEFAULT_DATA_DIR) -> object_permissions.PermissionPolicy:
    """Load the persisted policy, or return the conservative default.

    Parsing the file and rebuilding its rules cost about 1 ms with 246
    rules, one to three times per request. The parsed policy is now kept
    and returned for as long as the file still has the stat it was read
    under; a hit is one lstat.

    Every permission decision is made from what this returns, so the rule
    is: WHEN IN DOUBT, READ THE FILE. Nothing in this process is told when
    the policy changes (another worker's API call, the package installer,
    the daemon and an operator's editor all write it), so each call stats
    the file and compares (mtime_ns, ctime_ns, size, inode, device):

    - save_policy and the installer replace the file, which is a new inode
      even inside one timestamp tick and at the same size;
    - an edit in place moves mtime, and ctime, which cannot be set back the
      way mtime can (`touch -r`, a restore that preserves times);
    - the stat is taken BEFORE the read, so a write landing mid-read leaves
      a signature older than the content and the next call reads again.

    Nothing is kept, and the file is read on every call, when a stat cannot
    vouch for it: the file changed within _POLICY_CACHE_RACY_NS of being
    read (a second in-place write in the same tick would be invisible), it
    is a symlink (its target can change without it), it is missing (the
    default applies until a file appears), or it does not parse (the error
    is raised every time, never remembered and never papered over with an
    older policy).

    The policy returned is shared between callers. It is a frozen dataclass
    of frozen rules; the mappings inside (roles, user_roles, a rule's
    row_filter) are plain dicts and must be treated as read-only, as every
    caller already does.

    With DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS on, a stored ALLOW rule
    with a serious finding (a key that would narrow it was dropped) is
    returned marked not_applied and no decision is made from it
    (object_permissions.apply_fail_closed). The rule is still in `rules`, so
    the policy serialises and saves as before. Deny rules are never marked.
    If the findings cannot be worked out, this raises ValueError exactly as
    for a file that does not parse: no policy, so callers fail closed. With
    the setting off (the default) none of this runs.
    """
    try:
        key = os.fspath(base_dir)
    except TypeError:
        key = None
    fail_closed = object_permissions.fail_closed_widened_allows()
    entry = _POLICY_CACHE.get(key) if key is not None else None
    if (entry is not None and entry[3] == fail_closed
            and _policy_file_signature(entry[0]) == entry[1]):
        return entry[2]

    path = policy_path(base_dir)
    signature = _policy_file_signature(str(path))
    read_at = time.time_ns()
    try:
        if not path.exists():
            policy = None
        else:
            try:
                payload = json.loads(path.read_text())
            except json.JSONDecodeError as exc:
                raise ValueError("Permission policy file contains invalid JSON") from exc
            policy = object_permissions.policy_from_dict(payload)
            if fail_closed:
                try:
                    policy = object_permissions.apply_fail_closed(policy, payload)
                except Exception as exc:  # noqa: BLE001 -- unknown rules must not be applied
                    raise ValueError(
                        "Permission policy could not be checked for allow rules that apply more "
                        f"widely than written ({object_permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV} "
                        f"is on): {exc}"
                    ) from exc
    except BaseException:
        _drop_cached_policy(key)
        raise

    settled = (
        policy is not None
        and key is not None
        and signature is not None
        and read_at - max(signature[0], signature[1]) >= _POLICY_CACHE_RACY_NS
    )
    if not settled:
        _drop_cached_policy(key)
        return DEFAULT_POLICY if policy is None else policy
    with _POLICY_CACHE_LOCK:
        if key not in _POLICY_CACHE and len(_POLICY_CACHE) >= _POLICY_CACHE_MAX_DIRS:
            _POLICY_CACHE.clear()
        _POLICY_CACHE[key] = (str(path), signature, policy, fail_closed)
    return policy


def _policy_file_signature(path: str) -> tuple[int, int, int, int, int] | None:
    """(mtime_ns, ctime_ns, size, inode, device) of a regular file, without
    following a symlink; None for a symlink, a directory or nothing."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (info.st_mode & 0o170000) != 0o100000:
        return None
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_dev)


def _drop_cached_policy(key: str | None) -> None:
    if key is not None:
        with _POLICY_CACHE_LOCK:
            _POLICY_CACHE.pop(key, None)


def save_policy(
    policy: object_permissions.PermissionPolicy,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    keep_stored_mistakes: bool = True,
) -> Path:
    """Atomically save the permission policy.

    A rule the stored file holds with a SERIOUS finding (a misspelt
    `row_filter` the engine ignores, a deny that can never apply) is written
    back exactly as the file holds it, mistake included, when `policy` still
    carries it as the engine reads it. Every writer that loads the policy,
    changes something else and saves (a package install, a retraction) goes
    through here, and written as the engine reads it the misspelt key would
    be gone: the rule would become "an allow on every row" as if somebody
    had written that, and the finding and its alert would vanish. The
    engine reads the stored form and the rewritten form the same way
    (object_permissions.canonical_rule_key), so no decision changes; this
    holds whatever DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS says, and with
    it on it is also what keeps a stopped rule stopped.

    The same goes for a top-level key the engine ignores with a SERIOUS
    finding (a misspelt `rulez` or `admin_role`): it is written back under
    the same name with the same value. `policy` cannot carry a key the
    engine never read, so without this every such save would drop it, and
    its finding and alert with it. The engine goes on ignoring it, so no
    decision changes. An unknown key whose finding is not serious is
    dropped, as always.

    A rule load_policy marked not_applied MUST be written in its stored
    form: if that cannot be found again, nothing is written and ValueError
    is raised. A rule that is not marked and has no stored form with a
    serious finding is written as the engine reads it, as always.

    `keep_stored_mistakes=False` is for replace_policy only: an operator's
    own save, already checked, is written as given.
    """
    path = policy_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with policy_write_lock(base_dir):
        return _save_policy_locked(policy, base_dir, path, keep_stored_mistakes=keep_stored_mistakes)


def _save_policy_locked(
    policy: object_permissions.PermissionPolicy,
    base_dir: Path | str,
    path: Path,
    *,
    keep_stored_mistakes: bool,
) -> Path:
    payload = object_permissions.policy_to_dict(policy)
    if keep_stored_mistakes:
        as_stored, ignored_keys = _serious_mistakes_as_stored(base_dir)
        keys = [object_permissions.canonical_rule_key(rule) for rule in payload["rules"]]
        stopped = [index for index, rule in enumerate(policy.rules)
                   if rule.not_applied and rule.effect == "allow"]
        # Stopped rules first: each must get its stored form back.
        for index in stopped:
            matches = as_stored.get(keys[index])
            if not matches:
                raise ValueError(
                    f"Permission policy not saved: rule {index} is an allow that is not applied "
                    f"({object_permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV} is on) and the stored "
                    "rule it came from could not be found again; fix or remove it first "
                    "(GET /permissions/status lists it)."
                )
            payload["rules"][index] = matches.pop(0)
        for index in range(len(keys)):
            if index not in stopped and as_stored.get(keys[index]):
                payload["rules"][index] = as_stored[keys[index]].pop(0)
        for key, value in ignored_keys.items():
            payload.setdefault(key, value)

    _write_policy_file(path, _json_dump(payload))
    return path


def _serious_mistakes_as_stored(
    base_dir: Path | str,
) -> tuple[dict[str | None, list[Any]], dict[str, Any]]:
    """What the stored file holds with a serious finding, as the file holds it:

    - {the rule as the engine reads it: [the rule as stored, in file
      order]} for the rules, allow or deny;
    - {key: value} for the top-level keys the engine ignores (`rulez`,
      `admin_role`).

    Both empty when there is no stored policy or it cannot be judged."""
    found: dict[str | None, list[Any]] = {}
    ignored_keys: dict[str, Any] = {}
    try:
        stored = read_stored_payload(base_dir)
        if stored is None:
            return found, ignored_keys
        serious = [
            finding
            for finding in object_permissions.stored_policy_findings(stored, fail_closed=False)
            if finding["serious"]
        ]
        for finding in serious:
            key = finding["key"]
            if finding["index"] is None and key in stored and key not in object_permissions.POLICY_KEYS:
                ignored_keys[key] = stored[key]
        indexes = sorted({finding["index"] for finding in serious if finding["index"] is not None})
        for index in indexes:
            rule = stored["rules"][index]
            key = object_permissions.canonical_rule_key(rule)
            if key is not None:
                found.setdefault(key, []).append(rule)
    except Exception:  # noqa: BLE001 -- nothing kept: a stopped rule then refuses the save
        return {}, {}
    return found, ignored_keys


class CombiningSwitchUnconfirmed(ValueError):
    """A save would change how the policy's rules combine and does not carry
    the hash of the report that says what changes (DRON A1: "the operator
    confirms a report before switching"). Nothing was written.

    ``report`` is object_policy_diff.combining_switch_report's, ``report_hash``
    the digest to send back (``confirm_combining``), ``presented`` what the
    save sent, if anything."""

    def __init__(self, report: dict[str, Any], report_hash: str, presented: Any) -> None:
        import object_policy_diff

        self.report = report
        self.report_hash = report_hash
        self.presented = presented
        if presented is None:
            lead = (f"Saving this policy switches rule combining from {report['from']} to "
                    f"{report['to']}: read the report and send it back confirmed "
                    "(confirm_combining: combining_report_hash)")
        else:
            lead = ("The combining switch was not confirmed: the report changed since it was shown "
                    "(other rows, another policy) or the hash is not its hash; read it again")
        super().__init__(f"{lead}. {object_policy_diff.format_combining_report(report)}")


def replace_policy(
    payload: dict[str, Any],
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    confirm_combining: str | None = None,
) -> object_permissions.PermissionPolicy:
    """Validate and persist a policy an operator wrote (PUT /permissions/
    policy, the starter policy).

    A save is held to DRON before anything is written: a policy with a key
    the engine would drop, or a rule the package check refuses, raises
    object_permissions.PolicyDeclarationError (a ValueError) naming each
    rule and key. Rules the stored policy already holds, read the same way,
    are not judged again (object_permissions.policy_declaration_problems),
    so a policy GET /permissions/policy returned saves back -- unless the
    stored file holds a SERIOUS finding (a mistake that lets it allow more
    than written) and the save would write that rule back in its widened
    form: then it raises WidenedRuleKeptError (also a ValueError, 400) until
    the same save fixes or removes it (object_permissions.widened_findings_kept).

    A save that changes the policy's ``combining`` mode (either way) raises
    CombiningSwitchUnconfirmed, with the report of what changes
    (object_policy_diff.combining_switch_report: for a switch to dron-1,
    what each owner loses, per collection and action, on the box's rows),
    until ``confirm_combining`` is that report's hash for this policy.

    The whole read-check-write runs under policy_write_lock, so no other
    writer (another save, an install, a restore) changes the file between
    the checks and the write.
    """
    with policy_write_lock(base_dir):
        return _replace_policy_locked(payload, base_dir, confirm_combining=confirm_combining)


def _replace_policy_locked(
    payload: dict[str, Any],
    base_dir: Path | str,
    *,
    confirm_combining: str | None,
) -> object_permissions.PermissionPolicy:
    stored = read_stored_payload(base_dir)
    stored_rules = stored.get("rules") if isinstance(stored, dict) else None
    object_permissions.check_policy_declaration(
        payload, stored_rules=stored_rules if isinstance(stored_rules, list) else [])
    policy = object_permissions.policy_from_dict(payload)
    # Fail closed on a widening the stored file holds by mistake: saving it
    # back as the engine reads it would make it "written" with nobody having
    # decided it, and erase the report. The save must fix or remove it.
    kept = object_permissions.widened_findings_kept(stored, payload) if stored is not None else []
    if kept:
        raise object_permissions.WidenedRuleKeptError(kept)
    import object_policy_diff  # here: object_policy_diff imports this module

    report = object_policy_diff.combining_switch_report(stored, policy, base_dir)
    if report is not None:
        report_hash = object_policy_diff.combining_report_hash(report, policy)
        if confirm_combining != report_hash:
            raise CombiningSwitchUnconfirmed(report, report_hash, confirm_combining)
    save_policy(policy, base_dir=base_dir, keep_stored_mistakes=False)
    return policy


def read_stored_payload(base_dir: Path | str = DEFAULT_DATA_DIR) -> Any:
    """The stored policy file as JSON, or None when it is missing, cannot be
    read or is not JSON (load_policy reports those). Never raises."""
    try:
        path = policy_path(base_dir)
        if not path.exists():
            return None
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def stored_rule_payloads(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[Any]:
    """The rules of the stored policy as written, or [] when there are none
    to read. A save does not judge these again."""
    payload = read_stored_payload(base_dir)
    rules = payload.get("rules") if isinstance(payload, dict) else None
    return list(rules) if isinstance(rules, list) else []


def policy_warnings(payload: Any, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """The warnings (object_permissions.policy_warnings) for `payload`, with
    what this box holds as context: the collections that exist (a schema, a
    records file, an object; plus the starter policy's own), the roles its
    users hold, and each schema's fields (collection_fields). A context that cannot be read skips the check that needs it.
    Report only; never raises."""
    collections = None
    held_roles = None
    try:
        import object_collections  # late: object_collections imports this module

        collections = object_collections.existing_collection_names(base_dir=base_dir)
        collections |= {rule["collection"] for rule in starter_policy_payload()["rules"] if "collection" in rule}
    except Exception:  # noqa: BLE001
        collections = None
    try:
        import object_identity

        held_roles = {role for user in object_identity.list_users(base_dir=base_dir)
                      for role in user.get("roles") or ()}
    except Exception:  # noqa: BLE001
        held_roles = None
    declared_fields, stored_fields = collection_fields(base_dir)
    try:
        exempt = {object_permissions.canonical_rule_key(rule) for rule in starter_policy_payload()["rules"]}
        return object_permissions.policy_warnings(
            payload, collections=collections, held_roles=held_roles, exempt=exempt,
            declared_fields=declared_fields, stored_fields=stored_fields)
    except Exception:  # noqa: BLE001 -- a report must never take a route down
        return []


def collection_fields(
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> tuple[dict[str, set[str]] | None, dict[str, set[str]] | None]:
    """(declared, stored): for each collection with a schema file, the field
    names the schema declares and the columns its records file holds (its
    header line; the file's rows are not read). (None, None) when that
    cannot be read, which skips the checks that need it. Never raises."""
    try:
        import object_records  # late: both import this module's neighbours
        import object_schemas

        declared: dict[str, set[str]] = {}
        stored: dict[str, set[str]] = {}
        for summary in object_schemas.list_manual_schemas(base_dir=base_dir):
            name = summary["name"]
            declared[name] = {field["name"] for field in summary.get("fields") or []
                              if isinstance(field, dict) and isinstance(field.get("name"), str)}
            stored[name] = set(object_records.stored_field_names(name, base_dir=base_dir))
        return declared, stored
    except Exception:  # noqa: BLE001
        return None, None


def known_roles(base_dir: Path | str = DEFAULT_DATA_DIR) -> set[str] | None:
    """Every role this box gives a meaning to: one an identity user holds,
    or one the policy in force declares, assigns, treats as admin or names
    in a rule. None when neither can be read. Never raises."""
    roles: set[str] = set()
    read_any = False
    try:
        import object_identity

        roles |= {role for user in object_identity.list_users(base_dir=base_dir)
                  for role in user.get("roles") or ()}
        read_any = True
    except Exception:  # noqa: BLE001
        pass
    try:
        policy = load_policy(base_dir)
        roles |= set(policy.roles) | set(policy.admin_roles)
        roles |= {role for held in policy.user_roles.values() for role in held}
        roles |= {rule.principal.removeprefix("role:") for rule in policy.rules
                  if rule.principal.startswith("role:")}
        read_any = True
    except Exception:  # noqa: BLE001
        pass
    return roles if read_any else None


def schema_warnings(schema: Any, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """The warnings (object_schemas.schema_warnings) for one schema, with
    what this box holds as context: the roles it knows (known_roles) and the
    columns the collection's records file holds. Report only; never raises."""
    try:
        import object_records
        import object_schemas

        stored = None
        try:
            stored = object_records.stored_field_names(str(schema.get("name")), base_dir=base_dir)
        except Exception:  # noqa: BLE001
            stored = None
        warnings = object_schemas.schema_warnings(
            schema, known_roles=known_roles(base_dir), stored_fields=stored)
        try:
            import object_governance  # DRON A6 review (MED-2)

            warnings.extend(object_governance.guard_bypass_warnings(schema))
        except Exception:  # noqa: BLE001 -- a report must never take a route down
            pass
        return warnings
    except Exception:  # noqa: BLE001 -- a report must never take a route down
        return []


def stored_schema_warnings(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """schema_warnings for every schema file on the box, by collection name."""
    try:
        import object_records
        import object_schemas

        roles = known_roles(base_dir)
        out: list[dict[str, Any]] = []
        for schema in object_schemas.list_manual_schemas(base_dir=base_dir):
            try:
                stored = object_records.stored_field_names(schema["name"], base_dir=base_dir)
            except Exception:  # noqa: BLE001
                stored = None
            out.extend(object_schemas.schema_warnings(schema, known_roles=roles, stored_fields=stored))
        return out
    except Exception:  # noqa: BLE001
        return []


def stored_policy_findings(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """What the engine does today with each DRON mistake in the stored
    policy file (object_permissions.stored_policy_findings). The warnings
    (policy_warnings) are not in here: /permissions/status and the startup
    log add them, and no alert counts them. Report only; what load_policy does with a serious allow depends on
    DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS, and the finding says which.
    Never raises."""
    payload = read_stored_payload(base_dir)
    if payload is None:
        return []
    try:
        return object_permissions.stored_policy_findings(payload)
    except Exception:  # noqa: BLE001 -- a report must never take a route down
        return []


def stored_policy_warnings(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """policy_warnings for the stored policy file; [] when there is none."""
    payload = read_stored_payload(base_dir)
    return [] if payload is None else policy_warnings(payload, base_dir)


#: The staff roles a business assigns (decision 5, owner, 2026-11-30): keep
#: `registered` = customer and role:manager = staff; cashier and bookkeeper
#: are optional narrower staff roles, and owner sits above them all. Labels
#: and a sentence each -- what a role may do is the packages' rules, so a
#: preset grants nothing by being listed (permissions fail closed).
ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "owner": {"label": "Owner", "optional": False,
              "description": "Runs the business: everything a manager does, plus the books "
                             "(chart of accounts, journals, closing periods) and settings."},
    "manager": {"label": "Manager", "optional": False,
                "description": "Staff. Reads every sale, records payments, gives voids, refunds "
                               "and credits, approves corrections and expenses. Not the books."},
    "cashier": {"label": "Cashier", "optional": True,
                "description": "Till work only: rings up, takes payment, and corrects the sale "
                               "in hand before it is paid (a same-sale void). Voids of "
                               "other sales, refunds and credits are a manager's."},
    "finance": {"label": "Bookkeeper", "optional": True,
                "description": "Keeps the books: chart of accounts, journals, reconciliation, "
                               "closing periods, finance policy. Not the till."},
}


def starter_policy_payload() -> dict[str, Any]:
    """Return the documented starter policy for a fresh deployment.

    Role-based, with the smallest grants that keep a public staging site
    working once enforcement is on: anonymous visitors can run the public
    pages and read the probe demo records; signed-in users can write probe
    records. Admin-role subjects bypass rules entirely. Deployments should edit
    this per app rather than widen it in place.

    There is deliberately no rule for `registered` (or `public`) without a
    collection or an object_id. It used to be here -- "signed-in users can
    read and run objects" -- and a rule that names no resource matches every
    resource, so every signed-in account could run every object (runners,
    sweepers, hooks, generators a package gives only to a manager) and read
    every collection, and the row filters packages ship decided nothing: the
    engine returns the first allow rule that matches and never compares it
    with the others. What users may reach is what the installed packages'
    rules (and the operator's own, written per resource) grant.
    GET /permissions/unshipped flags such a rule as "wide" on a box that
    still has one. tests/test_starter_policy_scope.py pins this.
    """
    return {
        "access_mode": "role_based",
        # The role presets (decision 5, owner, 2026-11-30). Labels only: a
        # role grants what the installed packages' rules give it, nothing
        # more. `registered` (any signed-in account, no role) is a customer;
        # the rest are staff, and only manager is needed to run a shop.
        "roles": dict(ROLE_PRESETS),
        "rules": [
            {
                "effect": "allow",
                "principal": "public",
                "actions": ["execute"],
                "object_id": "site_home",
                "reason": "public home page",
            },
            {
                "effect": "allow",
                "principal": "public",
                "actions": ["execute"],
                "object_id": "system_dashboard",
                "reason": "public staging dashboard",
            },
            {
                "effect": "allow",
                "principal": "public",
                "actions": ["execute"],
                "object_id": "system_write_probe",
                "reason": "public write probe page",
            },
            {
                "effect": "allow",
                "principal": "public",
                "actions": ["read"],
                "collection": "dbbasic_probe",
                "reason": "probe records are public demo data",
            },
            {
                "effect": "allow",
                "principal": "registered",
                "actions": ["create", "update", "delete"],
                "collection": "dbbasic_probe",
                "reason": "signed-in users can write probe records",
            },
        ],
    }


def _json_dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"
