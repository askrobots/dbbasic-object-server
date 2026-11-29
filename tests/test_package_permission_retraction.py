"""A package upgrade brings the installed policy in line with what the package
now ships -- without touching a rule the operator wrote or edited.

Before this, `object_packages._merge_permission_rules` only ever APPENDED. A
package that deleted a rule (the 14 stale execute grants) or tightened one
(template_runs and thread_comments reads gained a row filter, which is a
different rule) fixed fresh installs only: a box that already had the package
kept the old, wider rule beside the new one, and an allow rule that is still
there still allows.

Three sources of truth, in the order they are trusted:

1. the package's recorded baseline (`data/package_baselines/<id>.json`,
   `permissions`): the rules it shipped at the last install. A rule in the
   baseline that the package no longer ships is retired automatically;
2. the fragment's explicit `retracted` list: rules an earlier version
   shipped. This is what reaches a box installed before baselines recorded
   permissions, where (1) has nothing to compare against;
3. the `package` tag on the live rule. Only a rule tagged as THIS package's
   and identical (everything but `reason`) to a retired one is removed. A
   rule the operator edited no longer matches; a rule the operator wrote has
   no tag. Both are kept and reported.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import object_identity
import object_package_baselines
import object_package_changes
import object_packages
import object_permission_store
import object_permissions
import object_records
import object_server

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"


# --- a synthetic package -----------------------------------------------------

READ_ALL = {"effect": "allow", "principal": "registered", "actions": ["read"],
            "collection": "things", "reason": "everybody reads everything"}
READ_OWN = {"effect": "allow", "principal": "registered", "actions": ["read"],
            "collection": "things", "row_filter": {"owner_id": "$user_id"},
            "reason": "a person reads their own things"}
PAGE = {"effect": "allow", "principal": "public", "actions": ["execute"],
        "object_id": "site_things", "reason": "the things page is public"}
WRITE_OWN = {"effect": "allow", "principal": "registered",
             "actions": ["create", "update", "delete"], "collection": "things",
             "row_filter": {"owner_id": "$user_id"}, "reason": "a person manages their own things"}


def _manifest(package_id, version):
    return {"id": package_id, "name": package_id, "version": version,
            "objects": [], "schemas": [], "permissions": [{"path": "permissions/rules.json"}]}


def _ship(root, package_id, version, rules, retracted=None):
    """Write (or rewrite: a new version) a package that ships only rules."""
    package_dir = root / package_id
    (package_dir / "permissions").mkdir(parents=True, exist_ok=True)
    (package_dir / object_packages.MANIFEST_FILE).write_text(
        json.dumps(_manifest(package_id, version)))
    fragment = {"rules": rules}
    if retracted is not None:
        fragment["retracted"] = retracted
    (package_dir / "permissions" / "rules.json").write_text(json.dumps(fragment))


class Box:
    def __init__(self, tmp_path):
        self.packages = tmp_path / "packages"
        self.data = tmp_path / "data"
        self.objects = tmp_path / "objects"
        self.objects.mkdir()

    def ship(self, package_id, version, rules, retracted=None):
        _ship(self.packages, package_id, version, rules, retracted)

    def install(self, package_id="app-things"):
        return object_packages.install_package(
            package_id, root=self.packages, base_dir=self.data,
            object_roots=[self.objects], allow_replace=True)

    def dry_run(self, package_id="app-things"):
        return object_packages.dry_run_package(
            package_id, root=self.packages, base_dir=self.data, object_roots=[self.objects])

    def policy(self):
        return object_permission_store.load_policy(self.data)

    def rules(self):
        return [_shape(rule) for rule in self.policy().rules]

    def forget_shipped_rules(self, package_id="app-things"):
        """Make this a box installed BEFORE baselines recorded permissions:
        the rules are in the policy, tagged, and nothing says who shipped
        what."""
        path = object_package_baselines.baseline_path(package_id, base_dir=self.data)
        baseline = json.loads(path.read_text())
        baseline.pop("permissions", None)
        path.write_text(json.dumps(baseline))

    def edit_policy(self, edit):
        payload = object_permissions.policy_to_dict(self.policy())
        edit(payload["rules"])
        object_permission_store.replace_policy(payload, self.data)


def _shape(rule):
    """A rule as (package tag, the fields that identify it)."""
    payload = rule if isinstance(rule, dict) else object_permissions.rule_to_dict(rule)
    return (payload.get("package"), payload["principal"], tuple(sorted(payload["actions"])),
            payload.get("collection") or payload.get("object_id"),
            json.dumps(payload.get("row_filter") or {}, sort_keys=True))


def _retractions(result, action=None):
    entries = result["permission_retractions"]
    return [entry for entry in entries if action is None or entry["action"] == action]


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


# =============================================================================
# The gap, and the baseline that closes it going forward
# =============================================================================

def test_an_upgrade_removes_a_rule_the_package_no_longer_ships(box):
    """The stale-grant case: version 2 deletes the public page grant."""
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()
    assert _shape({**PAGE, "package": "app-things"}) in box.rules()

    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    assert box.rules() == [_shape({**READ_OWN, "package": "app-things"})]
    removed = _retractions(upgrade, "remove")
    assert [(e["status"], e["because"], e["rule"]["object_id"]) for e in removed] == [
        ("removed", "no_longer_shipped", "site_things")]
    # Anonymous execution of an object later created under that id is refused.
    assert not object_permissions.check_permission(
        None, "execute", policy=box.policy(), object_id="site_things").allowed


def test_an_upgrade_replaces_a_tightened_rule_instead_of_keeping_both(box):
    """The template_runs case: the same grant with a row filter added is a
    DIFFERENT rule, so append-only left the wide one in force beside it."""
    box.ship("app-things", "1", [READ_ALL])
    box.install()
    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    assert box.rules() == [_shape({**READ_OWN, "package": "app-things"})]
    assert len(_retractions(upgrade, "remove")) == 1
    bob = object_permissions.PermissionSubject(user_id="bob")
    assert not object_permissions.check_permission(
        bob, "read", policy=box.policy(), collection="things",
        record={"id": "t1", "owner_id": "alice"}).allowed
    assert object_permissions.check_permission(
        bob, "read", policy=box.policy(), collection="things",
        record={"id": "t2", "owner_id": "bob"}).allowed


def test_a_reinstall_of_the_same_version_changes_nothing_and_reports_nothing(box):
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()
    before = box.rules()
    again = box.install()
    assert box.rules() == before
    assert again["permission_retractions"] == []
    assert again["permissions"][0]["new_rules"] == 0


def test_the_baseline_records_what_the_package_shipped(box):
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()
    baseline = object_package_baselines.load_baseline("app-things", base_dir=box.data)
    assert sorted(_shape(rule) for rule in baseline["permissions"]) == sorted(
        [_shape(READ_OWN), _shape(PAGE)])


# =============================================================================
# What the operator wrote or edited is never removed
# =============================================================================

def test_an_upgrade_keeps_a_rule_the_operator_added(box):
    box.ship("app-things", "1", [READ_ALL])
    box.install()
    mine = {"effect": "allow", "principal": "role:support", "actions": ["read", "update"],
            "collection": "things", "reason": "support fixes things"}
    box.edit_policy(lambda rules: rules.append(mine))

    box.ship("app-things", "2", [READ_OWN])
    box.install()

    assert _shape(mine) in box.rules()
    assert _shape({**READ_ALL, "package": "app-things"}) not in box.rules()


def test_an_upgrade_keeps_a_package_rule_the_operator_edited_and_says_so(box):
    """The operator narrowed the page grant from public to registered and
    left the package tag on it (GET the policy, edit, PUT it back). It is no
    longer the rule the package shipped, so retiring that rule must not
    take the operator's version with it."""
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()

    def narrow(rules):
        for rule in rules:
            if rule.get("object_id") == "site_things":
                rule["principal"] = "registered"
    box.edit_policy(narrow)
    edited = _shape({**PAGE, "principal": "registered", "package": "app-things"})
    # v1 reinstalled would put the shipped rule back beside the edit (the
    # append behaviour, unchanged); v2 no longer ships it at all.
    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    assert edited in box.rules()
    kept = _retractions(upgrade, "keep")
    assert [(e["status"], e["because"], _shape(e["rule"])) for e in kept] == [
        ("kept", "unaccounted", edited)]
    assert _retractions(upgrade, "remove") == []


def test_an_operator_rule_identical_to_a_retired_one_is_kept_and_reported(box):
    """The operator wrote the same grant by hand before the package was
    installed: the merge found it present and never tagged it. Nothing
    records it as the package's, so the package may not take it away -- but
    the operator is told it is now the only thing keeping that door open."""
    object_permission_store.replace_policy({"rules": [dict(PAGE)]}, box.data)
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()
    assert _shape(PAGE) in box.rules()            # untagged: the operator's

    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    assert _shape(PAGE) in box.rules()
    kept = _retractions(upgrade, "keep")
    assert [(e["because"], _shape(e["rule"])) for e in kept] == [("operator_rule", _shape(PAGE))]


def test_another_packages_identical_rule_is_not_removed(box):
    """Two packages ship the same rule; the first to install is the one
    tagged. When that one stops shipping it, the other still does, so the
    rule stays and changes hands rather than vanishing until the other's
    next install."""
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.ship("app-other", "1", [PAGE])
    box.install("app-things")
    box.install("app-other")
    assert box.rules().count(_shape({**PAGE, "package": "app-things"})) == 1

    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install("app-things")

    assert _shape({**PAGE, "package": "app-other"}) in box.rules()
    assert [(e["status"], e["because"]) for e in _retractions(upgrade, "reassign")] == [
        ("reassigned", "still_shipped_by:app-other")]
    # And when the second package drops it too, it goes.
    box.ship("app-other", "2", [])
    box.install("app-other")
    assert box.rules() == [_shape({**READ_OWN, "package": "app-things"})]


# =============================================================================
# A box installed before baselines recorded permissions
# =============================================================================

def test_a_legacy_box_keeps_an_unshipped_rule_nothing_retracts_and_reports_it(box):
    """With no record of what the old version shipped, a tagged rule the
    package does not ship is either an old shipped rule or the operator's
    edit of one. Those cannot be told apart, so it is not removed; it is
    reported on every install until somebody decides."""
    box.ship("app-things", "1", [READ_ALL, PAGE])
    box.install()
    box.forget_shipped_rules()

    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    assert _shape({**READ_ALL, "package": "app-things"}) in box.rules()
    assert sorted(e["because"] for e in _retractions(upgrade)) == ["unaccounted", "unaccounted"]
    assert _retractions(upgrade, "remove") == []


def test_a_legacy_box_drops_exactly_the_rules_the_package_retracts(box):
    box.ship("app-things", "1", [READ_ALL, PAGE, WRITE_OWN])
    box.install()
    box.forget_shipped_rules()

    box.ship("app-things", "2", [READ_OWN, WRITE_OWN], retracted=[
        {**READ_ALL, "reason": "replaced by the owner-filtered read"},
        {**PAGE, "reason": "the page is gone"}])
    upgrade = box.install()

    assert sorted(box.rules()) == sorted([
        _shape({**READ_OWN, "package": "app-things"}),
        _shape({**WRITE_OWN, "package": "app-things"})])
    removed = _retractions(upgrade, "remove")
    assert sorted((e["because"], e["why"]) for e in removed) == [
        ("retracted", "replaced by the owner-filtered read"),
        ("retracted", "the page is gone")]


def test_a_retraction_spares_the_operators_edit_of_the_retracted_rule(box):
    box.ship("app-things", "1", [READ_ALL])
    box.install()
    box.forget_shipped_rules()

    def narrow(rules):
        rules[0]["row_filter"] = {"status": "published"}
    box.edit_policy(narrow)

    box.ship("app-things", "2", [READ_OWN], retracted=[READ_ALL])
    upgrade = box.install()

    edited = _shape({**READ_ALL, "row_filter": {"status": "published"}, "package": "app-things"})
    assert edited in box.rules()
    assert _retractions(upgrade, "remove") == []


def test_a_retracted_rule_tagged_for_another_package_is_left_alone(box):
    box.ship("app-other", "1", [PAGE])
    box.install("app-other")
    box.ship("app-things", "1", [READ_OWN], retracted=[PAGE])
    install = box.install("app-things")
    assert _shape({**PAGE, "package": "app-other"}) in box.rules()
    assert _retractions(install, "remove") == []


def test_a_package_may_not_ship_a_rule_it_also_retracts(box):
    box.ship("app-things", "1", [READ_OWN, PAGE], retracted=[PAGE])
    assert any("both ships and retracts" in warning for warning in box.dry_run()["warnings"])
    with pytest.raises(object_packages.PackageInstallError, match="both ships and retracts"):
        box.install()
    assert box.policy().rules == ()


@pytest.mark.parametrize("retracted, message", [
    ("nope", "retracted must be a list"),
    ([{"effect": "allow"}], "retracted permission rule is invalid"),
    (["x"], "retracted rules must be objects"),
])
def test_an_invalid_retracted_list_blocks_the_install(box, retracted, message):
    box.ship("app-things", "1", [READ_OWN], retracted=retracted)
    with pytest.raises(object_packages.PackageInstallError, match=message):
        box.install()


# =============================================================================
# The operator can see what happened
# =============================================================================

def test_a_dry_run_lists_what_an_install_would_remove_and_writes_nothing(box):
    box.ship("app-things", "1", [READ_ALL, PAGE])
    box.install()
    before = box.rules()
    box.ship("app-things", "2", [READ_OWN])

    plan = box.dry_run()

    assert sorted((e["action"], e["because"]) for e in plan["permission_retractions"]) == [
        ("remove", "no_longer_shipped"), ("remove", "no_longer_shipped")]
    assert all("status" not in entry for entry in plan["permission_retractions"])
    assert box.rules() == before


def test_the_package_change_log_keeps_the_removed_rules(box):
    """The install response scrolls away; data/package_changes is the durable
    record, and a removed grant has to be reconstructible from it."""
    box.ship("app-things", "1", [READ_OWN, PAGE])
    box.install()
    box.ship("app-things", "2", [READ_OWN])
    upgrade = box.install()

    details = object_package_changes.dry_run_change_details(upgrade)
    assert [(e["action"], e["rule"]["object_id"], e["rule"]["principal"])
            for e in details["permission_retractions"]] == [("remove", "site_things", "public")]
    stored = object_package_changes.append_package_change(
        package_id="app-things", action="installed", details=details, base_dir=box.data)
    assert stored["details"]["permission_retractions"][0]["rule"]["actions"] == ["execute"]


def test_the_unshipped_report_lists_rules_no_installed_package_ships(box):
    mine = {"effect": "allow", "principal": "role:support", "actions": ["read"],
            "collection": "things", "reason": "support reads things"}
    box.ship("app-things", "1", [READ_ALL, PAGE])
    box.install()
    box.forget_shipped_rules()
    box.edit_policy(lambda rules: rules.append(mine))
    box.ship("app-things", "2", [READ_OWN], retracted=[PAGE])   # on disk, not yet installed

    report = object_packages.unshipped_permission_rules(roots=[box.packages], base_dir=box.data)

    listed = {_shape(entry["rule"]): entry["state"] for entry in report["rules"]}
    assert listed == {
        _shape(mine): "operator",
        _shape({**PAGE, "package": "app-things"}): "retracted",
        _shape({**READ_ALL, "package": "app-things"}): "unaccounted",
    }
    assert report["installed_packages"] == ["app-things"]
    assert report["policy_rules"] == 3 and report["count"] == 3

    box.install()
    after = object_packages.unshipped_permission_rules(roots=[box.packages], base_dir=box.data)
    assert {_shape(e["rule"]): e["state"] for e in after["rules"]} == {
        _shape(mine): "operator",
        _shape({**READ_ALL, "package": "app-things"}): "unaccounted",
    }


def test_the_unshipped_report_names_a_rule_whose_package_is_gone(box):
    box.ship("app-things", "1", [PAGE])
    box.install()
    shutil.rmtree(box.packages / "app-things")
    report = object_packages.unshipped_permission_rules(roots=[box.packages], base_dir=box.data)
    assert [(e["state"], e["package"]) for e in report["rules"]] == [
        ("package_missing", "app-things")]


# =============================================================================
# The real packages: a box installed before today's rule changes, upgraded
# =============================================================================

# What the packages shipped before d281173 (the 14 stale execute grants) and
# aa217fe (unfiltered reads of template_runs and thread_comments), written
# out rather than derived from the `retracted` lists they are checked against.
OLD_RULES = {
    "app-articles": [("public", ["execute"], {"object_id": "site_articles"})],
    "app-catalog": [("public", ["execute"], {"object_id": "site_products"}),
                    ("public", ["execute"], {"object_id": "site_locations"})],
    "app-contacts": [("public", ["execute"], {"object_id": "site_contacts"})],
    "app-finance": [("public", ["execute"], {"object_id": "site_accounts"}),
                    ("public", ["execute"], {"object_id": "site_journals"})],
    "app-invoices": [("public", ["execute"], {"object_id": "site_invoices"})],
    "app-kitchen": [("registered", ["execute"], {"object_id": "system_kitchen_attention"})],
    "app-links": [("public", ["execute"], {"object_id": "site_links"})],
    "app-notes": [("public", ["execute"], {"object_id": "site_notes"})],
    "app-orders": [("public", ["execute"], {"object_id": "site_orders"})],
    "app-projects": [("public", ["execute"], {"object_id": "site_projects"})],
    "app-tasks": [("public", ["execute"], {"object_id": "site_tasks"})],
    "app-templates": [("public", ["execute"], {"object_id": "site_templates"})],
    "app-runner": [("registered", ["read"], {"collection": "template_runs"})],
    "app-thread": [("registered", ["read"], {"collection": "thread_comments"})],
}


def _old_rule(principal, actions, target):
    return {"effect": "allow", "principal": principal, "actions": actions, **target,
            "reason": "as shipped before 2026-11-28"}


def _package_closure(names):
    ordered = []

    def visit(name):
        if name in ordered:
            return
        manifest = json.loads((PACKAGES_ROOT / name / "dbbasic-package.json").read_text())
        for dep in manifest.get("dependencies", []):
            visit(dep if isinstance(dep, str) else dep["id"])
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


def _legacy_install(package_id, data, objects):
    """Install today's package, then put the policy and baseline back the way
    a pre-2026-11-28 box has them: the old rules present and tagged, and no
    record of which rules the package shipped."""
    for name in _package_closure([package_id]):
        object_packages.install_package(
            name, root=PACKAGES_ROOT, base_dir=data, object_roots=[objects])
    payload = object_permissions.policy_to_dict(object_permission_store.load_policy(data))
    for principal, actions, target in OLD_RULES[package_id]:
        payload["rules"].append({**_old_rule(principal, actions, target), "package": package_id})
    object_permission_store.replace_policy(payload, data)
    path = object_package_baselines.baseline_path(package_id, base_dir=data)
    baseline = json.loads(path.read_text())
    baseline.pop("permissions", None)
    path.write_text(json.dumps(baseline))


@pytest.mark.parametrize("package_id", sorted(OLD_RULES))
def test_upgrading_a_box_installed_before_the_rule_changes_drops_the_old_rules(
        package_id, tmp_path):
    data, objects = tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _legacy_install(package_id, data, objects)
    old = [_shape({**_old_rule(*rule), "package": package_id}) for rule in OLD_RULES[package_id]]
    live = [_shape(rule) for rule in object_permission_store.load_policy(data).rules]
    assert all(shape in live for shape in old)            # the legacy state is real

    upgrade = object_packages.install_package(
        package_id, root=PACKAGES_ROOT, base_dir=data, object_roots=[objects],
        allow_replace=True)

    live = [_shape(rule) for rule in object_permission_store.load_policy(data).rules]
    assert [shape for shape in old if shape in live] == []
    removed = [_shape(entry["rule"]) for entry in _retractions(upgrade, "remove")]
    assert sorted(removed) == sorted(old)
    assert all(entry["because"] == "retracted" and entry["why"]
               for entry in _retractions(upgrade, "remove"))
    # Nothing the package ships today was taken with them.
    shipped = json.loads((PACKAGES_ROOT / package_id / "permissions" / "rules.json").read_text())
    for rule in shipped["rules"]:
        assert _shape({**rule, "package": package_id}) in live


def test_no_package_retracts_a_rule_that_any_package_ships():
    """A retraction naming a rule some package still ships would remove it on
    a legacy box (no baseline says the other package ships it) until that
    package's next install put it back."""
    shipped, retracted = {}, []
    for manifest_path in sorted(PACKAGES_ROOT.glob("*/dbbasic-package.json")):
        manifest = json.loads(manifest_path.read_text())
        for entry in manifest.get("permissions", []):
            fragment = json.loads((manifest_path.parent / entry["path"]).read_text())
            for rule in fragment["rules"]:
                key = object_packages._rule_merge_key(object_permissions.rule_from_dict(rule))
                shipped[key] = manifest["id"]
            for rule in fragment.get("retracted", []):
                assert rule.get("reason"), f"{manifest['id']}: a retraction says why"
                retracted.append((manifest["id"], object_packages._rule_merge_key(
                    object_permissions.rule_from_dict(rule))))
    assert retracted, "the 2026-11-28 retractions are gone"
    assert [(package, shipped[key]) for package, key in retracted if key in shipped] == []


# --- through the real HTTP API, enforcement on --------------------------------

class Site:
    def __init__(self, tmp_path, monkeypatch):
        self.data = tmp_path / "data"
        self.root = tmp_path / "objects"
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES", "DBBASIC_PACKAGES_DIR",
                     "DBBASIC_PRIVATE_PACKAGES_DIR"):
            monkeypatch.delenv(name, raising=False)
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]

    def user(self, user_id):
        object_identity.create_user({"user_id": user_id, "roles": []}, base_dir=self.data)
        session = object_identity.create_session({"user_id": user_id}, base_dir=self.data)
        return [("authorization", f"Bearer {session['token']}")]

    def call(self, path, method="GET", payload=None, headers=()):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        scope_headers = [(b"accept", b"application/json"), (b"content-type", b"application/json")]
        scope_headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": method, "path": path, "query_string": b"",
                 "headers": scope_headers, "client": ("127.0.0.1", 12345)}
        asyncio.run(object_server.app(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], json.loads(raw.decode("utf-8"))


def test_an_upgraded_box_stops_showing_other_users_runs_over_the_api(tmp_path, monkeypatch):
    """The consequence, end to end: on a box that had app-runner before the
    read rule was tightened, bob could list alice's runs after the upgrade
    because the old unfiltered rule was still in the policy."""
    site = Site(tmp_path, monkeypatch)
    _legacy_install("app-runner", site.data, site.root)
    alice, bob = site.user("alice"), site.user("bob")
    object_records.create_collection_record(
        "templates", {"id": "t1", "name": "T", "body": "b", "handler": "echo",
                      "owner_id": "alice"}, base_dir=site.data, preserve_read_only=True)
    object_records.create_collection_record(
        "template_runs", {"id": "run-1", "template_id": "t1", "template_name": "T",
                          "handler": "echo", "status": "succeeded", "owner_id": "alice",
                          "output": "ALICE-OUTPUT"},
        base_dir=site.data, preserve_read_only=True)
    status, flags = site.call("/permissions/status", headers=site.admin)
    assert status == 200 and flags["permissions"]["enforcement_enabled"]
    # The legacy box really does leak (the state the upgrade has to fix).
    status, body = site.call("/collections/template_runs/records/run-1", headers=bob)
    assert status == 200 and body["record"]["output"] == "ALICE-OUTPUT"

    object_packages.install_package(
        "app-runner", root=PACKAGES_ROOT, base_dir=site.data, object_roots=[site.root],
        allow_replace=True)

    status, _ = site.call("/collections/template_runs/records/run-1", headers=bob)
    assert status in (403, 404)
    status, body = site.call("/collections/template_runs/records", headers=bob)
    assert status == 200 and body["records"] == []
    status, body = site.call("/collections/template_runs/records/run-1", headers=alice)
    assert status == 200 and body["record"]["output"] == "ALICE-OUTPUT"


def test_the_unshipped_endpoint_is_admin_only_and_reports_the_policy(tmp_path, monkeypatch):
    site = Site(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(PACKAGES_ROOT))
    _legacy_install("app-notes", site.data, site.root)
    alice = site.user("alice")

    assert site.call("/permissions/unshipped")[0] in (401, 403)
    assert site.call("/permissions/unshipped", headers=alice)[0] in (401, 403)
    assert site.call("/permissions/unshipped", method="POST", headers=site.admin)[0] == 405

    status, body = site.call("/permissions/unshipped", headers=site.admin)
    assert status == 200 and body["status"] == "ok"
    assert [(e["state"], e["package"], e["rule"]["object_id"]) for e in body["rules"]] == [
        ("retracted", "app-notes", "site_notes")]


# =============================================================================
# The retraction lists are complete (read from this checkout's git history)
# =============================================================================

def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True,
                          text=True, timeout=120)


def _rule_key(rule):
    return object_packages._rule_merge_key(object_permissions.rule_from_dict(rule))


def test_every_rule_a_package_shipped_and_then_dropped_is_retracted():
    """A box installed before baselines recorded rules only loses a withdrawn
    rule if the package RETRACTS it, and nothing reminds an author to write
    that entry: deleting or tightening a rule in rules.json looks finished,
    passes every other test, and fixes fresh installs only -- the bug this
    file exists for.

    So this reads every version of every package's permissions file that
    git can reach from HEAD and requires each rule that was ever shipped,
    and is not shipped now, to be in that package's `retracted` list. If it
    fails, paste the printed rules into `retracted` (with a `reason` saying
    why they went). Local history only; skipped where there is none (an
    export without .git), and a shallow clone simply checks less.
    """
    if shutil.which("git") is None or _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        pytest.skip("no git history to read")

    missing = []
    for manifest_path in sorted(PACKAGES_ROOT.glob("*/dbbasic-package.json")):
        manifest = json.loads(manifest_path.read_text())
        for entry in manifest.get("permissions", []):
            relative = f"packages/{manifest_path.parent.name}/{entry['path']}"
            fragment = json.loads((ROOT / relative).read_text())
            accounted = {_rule_key(rule) for rule in fragment["rules"]}
            accounted |= {_rule_key(rule) for rule in fragment.get("retracted", [])}
            commits = _git("log", "--format=%H", "--", relative)
            if commits.returncode != 0:
                pytest.skip(f"git log failed: {commits.stderr.strip()[:200]}")
            for commit in commits.stdout.split():
                shown = _git("show", f"{commit}:{relative}")
                if shown.returncode != 0:
                    continue                      # the commit that deleted or moved the file
                try:
                    old = json.loads(shown.stdout)
                except json.JSONDecodeError:
                    continue
                for rule in (old.get("rules", []) if isinstance(old, dict) else old):
                    try:
                        key = _rule_key(rule)
                    except (ValueError, AttributeError):
                        continue                  # never installable, so never installed
                    if key not in accounted:
                        accounted.add(key)
                        slim = {k: v for k, v in rule.items() if k != "reason"}
                        missing.append(f"{manifest['id']} (last shipped in {commit[:7]}): "
                                       f"{json.dumps(slim)}")
    assert missing == [], (
        f"{len(missing)} rule(s) were shipped and are no longer shipped, but are not in "
        "their package's `retracted` list, so an installed box keeps them:\n  "
        + "\n  ".join(missing))
