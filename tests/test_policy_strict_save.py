"""Saving the deployment policy is held to DRON; reading it is not.

Two moments, treated differently (docs/permissions-model.md, docs/dron.md):

- SAVING (PUT /permissions/policy, object_permission_store.replace_policy)
  is a new write by an operator. A policy the schema refuses in a way that
  changes meaning is refused before anything is written, with a 400 naming
  the rule (index, package tag) and the key. A misspelt `row_filter` used to
  be dropped, turning an own-rows allow into an allow on every row.
- READING the stored file never refuses and never changes a decision: a box
  that has such a rule on disk decides exactly as it did, and says so in
  /admin/status, /permissions/status, /permissions/unshipped and the
  startup log.

And a save is not refused over rules the operator did not just write: a
policy the server produced (GET, then PUT unchanged) always saves back, on a
box with every shipped package installed and on one carrying older rules.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest

import object_packages
import object_permission_store
import object_permissions
import object_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dron_schema  # noqa: E402  (the worklist: POLICY_ENGINE_LAXER)

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"
# A reason no alert or log line may repeat: /permissions/unshipped shows
# rules whole, the status surfaces name them by index, package and key only.
REASON = "made-up reason text that must not reach an alert"

OWN_ROWS = {
    "effect": "allow", "principal": "role:sales", "actions": ["read"],
    "collection": "contacts", "row_filter": {"owner_id": "$user_id"}, "reason": REASON,
}
TYPO = {**{k: v for k, v in OWN_ROWS.items() if k != "row_filter"},
        "rowfilter": {"owner_id": "$user_id"}}


class Box:
    def __init__(self, tmp_path, monkeypatch):
        self.data = tmp_path / "data"
        self.objects = tmp_path / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.objects))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(PACKAGES_ROOT))
        monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
        monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES", "DBBASIC_PRIVATE_PACKAGES_DIR"):
            monkeypatch.delenv(name, raising=False)
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]
        records = self.data / "collections" / "contacts" / "records.tsv"
        records.parent.mkdir(parents=True, exist_ok=True)
        records.write_text("id\tname\towner_id\nc1\tAda\t7\nc2\tBob\t8\n")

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

    def write_by_hand(self, payload):
        path = object_permission_store.policy_path(self.data)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2))

    def file_text(self):
        return object_permission_store.policy_path(self.data).read_text()

    def sales_sees(self):
        status, body = self.call("/collections/contacts/records",
                                 headers=[("x-dbbasic-user-id", "7"), ("x-dbbasic-roles", "sales")])
        assert status == 200, body
        return sorted(record["id"] for record in body["records"])


def policy(*rules):
    return {"access_mode": "role_based", "rules": [dict(rule) for rule in rules]}


# ---- A. saving --------------------------------------------------------------


def test_a_misspelt_row_filter_is_refused_at_save_and_nothing_is_written(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    assert box.call("/permissions/policy", "PUT", policy(OWN_ROWS), box.admin)[0] == 200
    before = box.file_text()
    assert box.sales_sees() == ["c1"]

    status, body = box.call("/permissions/policy", "PUT", policy(OWN_ROWS, TYPO), box.admin)

    assert status == 400
    assert "rule 1: unknown key 'rowfilter' (did you mean 'row_filter'?)" in body["error"]
    assert "nothing was saved" in body["error"]
    assert body["problems"] == [{"index": 1, "package": None, "key": "rowfilter",
                                 "message": "unknown key 'rowfilter' (did you mean 'row_filter'?)"}]
    assert box.file_text() == before
    assert box.sales_sees() == ["c1"]


def test_the_refusal_names_the_package_tag_and_every_mistake(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    bad = {**TYPO, "package": "app-contacts", "expires_at": "tomorrow"}
    status, body = box.call(
        "/permissions/policy", "PUT", {**policy(bad), "admin_role": []}, box.admin)
    assert status == 400
    assert "rule 0 (package app-contacts): unknown key 'rowfilter'" in body["error"]
    assert "rule 0 (package app-contacts): expires_at 'tomorrow'" in body["error"]
    assert "policy key 'admin_role': unknown key 'admin_role' (did you mean 'admin_roles'?)" in body["error"]
    assert {(p["index"], p["package"], p["key"]) for p in body["problems"]} == {
        (0, "app-contacts", "rowfilter"), (0, "app-contacts", "expires_at"), (None, None, "admin_role")}
    assert not object_permission_store.policy_path(box.data).exists()


def test_the_starter_policy_still_installs():
    payload = object_permission_store.starter_policy_payload()
    assert object_permissions.policy_declaration_problems(payload) == []


@pytest.mark.parametrize("label,payload,why", test_dron_schema.POLICY_ENGINE_LAXER,
                         ids=[case[0] for case in test_dron_schema.POLICY_ENGINE_LAXER])
def test_every_case_the_engine_reads_loosely_is_refused_at_save(tmp_path, label, payload, why):
    with pytest.raises(object_permissions.PolicyDeclarationError) as refused:
        object_permission_store.replace_policy(copy.deepcopy(payload), tmp_path)
    assert refused.value.problems and all(p["key"] for p in refused.value.problems)
    assert not object_permission_store.policy_path(tmp_path).exists()


@pytest.mark.parametrize("label,payload", test_dron_schema.POLICY_BOTH_ACCEPT,
                         ids=[case[0] for case in test_dron_schema.POLICY_BOTH_ACCEPT])
def test_every_policy_both_accept_saves(tmp_path, label, payload):
    """A switch of combining mode saves once its report is confirmed (the
    held save is tests/test_policy_combining.py's)."""
    try:
        object_permission_store.replace_policy(copy.deepcopy(payload), tmp_path)
    except object_permission_store.CombiningSwitchUnconfirmed as held:
        object_permission_store.replace_policy(copy.deepcopy(payload), tmp_path,
                                               confirm_combining=held.report_hash)


def test_a_new_rule_next_to_kept_ones_is_still_judged(tmp_path, monkeypatch):
    """Keeping stored rules is per rule: an operator's new rule is checked
    even when the rest of the policy is old."""
    box = Box(tmp_path, monkeypatch)
    legacy = {**OWN_ROWS, "principal": "sales"}  # matches nobody; stored by an older box
    box.write_by_hand(policy(legacy))
    status, body = box.call("/permissions/policy", "GET", headers=box.admin)
    produced = body["policy"]
    assert box.call("/permissions/policy", "PUT", produced, box.admin)[0] == 200
    produced["rules"].append(dict(legacy, collection="other"))
    status, body = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 400
    assert [(p["index"], p["key"]) for p in body["problems"]] == [(1, "principal")]


def test_a_stored_rule_copied_with_its_misspelt_key_is_judged(tmp_path, monkeypatch):
    """The file's own text, typo included, is not what GET returns: saving
    it would drop the key again, so it is refused like any new typo."""
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand(policy(TYPO))
    status, body = box.call("/permissions/policy", "PUT", policy(TYPO), box.admin)
    assert status == 400 and body["problems"][0]["key"] == "rowfilter"


# ---- round trips: a policy the server produced always saves back ------------


def _round_trip(box):
    status, body = box.call("/permissions/policy", headers=box.admin)
    assert status == 200 and body["policy"] is not None
    before = box.file_text()
    status, saved = box.call("/permissions/policy", "PUT", body["policy"], box.admin)
    assert status == 200, saved
    assert saved["policy"] == body["policy"]
    assert box.file_text() == before


def test_round_trip_on_a_box_with_every_shipped_package_installed(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    object_permission_store.replace_policy(object_permission_store.starter_policy_payload(), box.data)
    pending = sorted(path.name for path in PACKAGES_ROOT.iterdir()
                     if (path / object_packages.MANIFEST_FILE).is_file())
    while pending:  # dependencies first: retry until nothing more installs
        installed = []
        for package_id in pending:
            try:
                object_packages.install_package(package_id, root=PACKAGES_ROOT, base_dir=box.data,
                                                object_roots=[box.objects])
            except object_packages.PackageInstallError:
                continue
            installed.append(package_id)
        assert installed, f"these shipped packages do not install: {pending}"
        pending = [package_id for package_id in pending if package_id not in installed]
    stored = json.loads(box.file_text())
    assert len({rule.get("package") for rule in stored["rules"]}) > 20
    _round_trip(box)
    # Nothing to report either: every shipped rule is DRON.
    assert object_permission_store.stored_policy_findings(box.data) == []


# Rules an older box may hold that today's check refuses. None is something
# the operator writes in this save, so none may refuse it. None of them is a
# serious finding: those block a save that keeps them (tests below).
OLDER_RULES = [
    {"effect": "allow", "principal": "registered", "actions": ["read", "execute"],
     "reason": "signed-in users can read and run objects"},  # the old starter's wide rule
    {"effect": "ALLOW", "principal": "public", "actions": ["read"], "collection": "news",
     "package": "app-news-old"},
    {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "posts",
     "row_filter": {"is_public": True}, "package": "app-forum"},
    {"effect": "allow", "principal": "admin", "actions": ["update"], "collection": "posts"},
    {"effect": "allow", "principal": "role:manager", "actions": ["read", "reed"],
     "collection": "legacy-orders", "package": "app-orders"},
    {"effect": "deny", "principal": "registered", "actions": ["delete", "delete"], "collection": "posts"},
    {"effect": "allow", "principal": "public", "actions": ["read"], "collection": 5},
]


def test_round_trip_on_a_box_upgraded_from_an_older_rule_set(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    payload = object_permission_store.starter_policy_payload()
    payload["rules"] += copy.deepcopy(OLDER_RULES)
    payload["user_roles"] = {"7": ["sales", "sales", 3]}
    payload["access_mode"] = None
    box.write_by_hand(payload)
    assert object_permissions.policy_declaration_problems(payload), "the fixture must hold old mistakes"
    # The first save writes the engine's reading; from then on it is a fixed point.
    status, body = box.call("/permissions/policy", headers=box.admin)
    status, saved = box.call("/permissions/policy", "PUT", body["policy"], box.admin)
    assert status == 200, saved
    _round_trip(box)


def test_round_trip_keeps_old_package_rules_after_an_install(tmp_path, monkeypatch):
    """The package installer rewrites the file; the old rules it carries
    forward are still the box's own, and still save back."""
    box = Box(tmp_path, monkeypatch)
    payload = object_permission_store.starter_policy_payload()
    payload["rules"] += copy.deepcopy(OLDER_RULES)
    box.write_by_hand(payload)
    object_packages.install_package("app-notes", root=PACKAGES_ROOT, base_dir=box.data,
                                    object_roots=[box.objects])
    _round_trip(box)


# ---- B. reading: decisions unchanged, findings reported ---------------------


def test_a_hand_written_typo_still_decides_as_before_and_is_reported(tmp_path, monkeypatch, capsys):
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand(policy(TYPO))
    reference = object_permissions.PermissionPolicy(
        access_mode="role_based",
        rules=(object_permissions.rule_from_dict({k: v for k, v in TYPO.items() if k != "rowfilter"}),))

    # Decisions: exactly the engine's old reading (the filter dropped), so
    # the sales user still reads every row, through the HTTP app too.
    assert object_permission_store.load_policy(box.data) == reference
    assert box.sales_sees() == ["c1", "c2"]

    # Reported where an operator looks.
    status, admin_status = box.call("/admin/status", headers=box.admin)
    assert status == 200
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert "rule 0 key 'rowfilter'" in alert
    assert "this allow applies to every row" in alert
    assert "rename it to 'row_filter'" in alert
    # The widened allow is in effect: the alert says so, never "nothing was changed".
    assert "These rules ARE in effect right now" in alert and "Nothing was changed" not in alert

    status, permissions = box.call("/permissions/status", headers=box.admin)
    [finding] = [f for f in permissions["policy"]["findings"] if f.get("kind") != "warning"]
    assert finding["serious"] is True and finding["index"] == 0 and finding["key"] == "rowfilter"
    assert any("rule 0 key 'rowfilter'" in w for w in permissions["warnings"])

    status, unshipped = box.call("/permissions/unshipped", headers=box.admin)
    assert status == 200 and unshipped["findings"] == [finding]

    object_server._note_policy_findings()
    log = capsys.readouterr().err
    assert "SERIOUS permission policy mistake, rule 0 key 'rowfilter'" in log

    # None of it repeats the rule's reason text (unshipped shows the rule whole).
    surfaces = [alert, json.dumps(permissions["warnings"]), json.dumps(finding), log]
    assert not any(REASON in text for text in surfaces)
    assert any(REASON in json.dumps(entry) for entry in unshipped["rules"])

    # And still deciding as before after all that reading.
    assert box.sales_sees() == ["c1", "c2"]


@pytest.mark.parametrize("deny_rule,key", [
    ({"principal": "sales"}, "principal"),
    ({"expires_at": "next week"}, "expires_at"),
    ({"row_filter": {"owner_id": "$userid"}}, "row_filter"),
])
def test_a_deny_that_never_applies_is_reported_as_serious_and_still_never_applies(
        tmp_path, monkeypatch, deny_rule, key):
    box = Box(tmp_path, monkeypatch)
    grant = {k: v for k, v in OWN_ROWS.items() if k != "row_filter"}  # every row
    deny = {"effect": "deny", "principal": "role:sales", "actions": ["read"],
            "collection": "contacts", "reason": REASON, **deny_rule}
    box.write_by_hand(policy(grant, deny))
    assert box.sales_sees() == ["c1", "c2"]  # the deny is off, as it always was

    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert (finding["index"], finding["key"], finding["serious"]) == (1, key, True)
    assert "this deny never applies" in finding["today"]
    status, admin_status = box.call("/admin/status", headers=box.admin)
    assert any(f"rule 1 key '{key}'" in alert for alert in admin_status["alerts"])


def test_a_mistake_that_does_not_widen_is_reported_but_not_as_serious(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand(policy({**OWN_ROWS, "effect": "ALLOW"}))
    assert box.sales_sees() == ["c1"]
    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert finding["serious"] is False and finding["today"] == "read as 'allow'"
    status, admin_status = box.call("/admin/status", headers=box.admin)
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert "none widens access" in alert


def test_a_clean_policy_has_no_findings_and_no_alert(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand(policy(OWN_ROWS))
    assert object_permission_store.stored_policy_findings(box.data) == []
    status, admin_status = box.call("/admin/status", headers=box.admin)
    assert not any("Permission policy file has" in alert for alert in admin_status["alerts"])


def test_a_restore_preview_names_the_mistakes_in_the_policy_it_would_put_back(tmp_path):
    """A restore is not refused for them (it puts the box's own file back),
    but the preview compares only the engine's reading, where a dropped key
    is invisible; the findings say what that reading hides."""
    import io
    import tarfile

    import object_policy_diff

    data = tmp_path / "data"
    object_permission_store.replace_policy(policy(OWN_ROWS), data)
    archive = tmp_path / "snapshot.tar.gz"
    raw = json.dumps(policy(TYPO)).encode("utf-8")
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo(object_policy_diff.POLICY_MEMBER)
        member.size = len(raw)
        tar.addfile(member, io.BytesIO(raw))

    diff = object_policy_diff.restore_policy_diff(archive, data)
    [finding] = diff["findings"]
    assert (finding["index"], finding["key"], finding["serious"]) == (0, "rowfilter", True)
    text = object_policy_diff.format_policy_diff(diff)
    assert "! rule 0 key 'rowfilter': the engine ignores this key, so this allow applies to every row" in text
    assert REASON not in text


# ---- a save must not silently write a serious finding back -------------------


def _alerts(box):
    status, body = box.call("/admin/status", headers=box.admin)
    assert status == 200
    return [alert for alert in body["alerts"] if "Permission policy file has" in alert]


def _typo_box(tmp_path, monkeypatch, *extra):
    box = Box(tmp_path, monkeypatch)
    other = {"effect": "allow", "principal": "public", "actions": ["read"], "collection": "news"}
    box.write_by_hand(policy(other, {**TYPO, "package": "app-contacts"}, *extra))
    status, body = box.call("/permissions/policy", headers=box.admin)
    return box, body["policy"]


def test_get_then_put_with_a_stored_widening_typo_is_refused_and_the_file_is_unchanged(tmp_path, monkeypatch):
    box, produced = _typo_box(tmp_path, monkeypatch)
    before = box.file_text()
    status, body = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 400
    assert "rule 1 (package app-contacts) key 'rowfilter'" in body["error"]
    assert "this allow applies to every row" in body["error"]
    assert "rename it to 'row_filter'" in body["error"]
    assert "Fix or remove that rule in the same save" in body["error"]
    [problem] = body["problems"]
    assert (problem["index"], problem["package"], problem["key"], problem["serious"]) == (
        1, "app-contacts", "rowfilter", True)
    assert REASON not in body["error"]
    assert box.file_text() == before
    assert _alerts(box) and box.sales_sees() == ["c1", "c2"]


def test_the_same_put_with_the_rule_fixed_saves_and_the_alert_is_gone(tmp_path, monkeypatch):
    box, produced = _typo_box(tmp_path, monkeypatch)
    produced["rules"][1]["row_filter"] = {"owner_id": "$user_id"}
    status, body = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 200, body
    assert _alerts(box) == []
    assert box.sales_sees() == ["c1"]


def test_the_same_put_with_the_rule_removed_saves(tmp_path, monkeypatch):
    box, produced = _typo_box(tmp_path, monkeypatch)
    del produced["rules"][1]
    status, body = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 200, body
    assert _alerts(box) == []


def test_an_unrelated_edit_while_the_finding_stands_is_refused_naming_it(tmp_path, monkeypatch):
    box, produced = _typo_box(tmp_path, monkeypatch)
    before = box.file_text()
    produced["roles"] = {"sales": {"label": "Sales"}}
    produced["rules"].insert(0, {"effect": "allow", "principal": "public", "actions": ["read"],
                                 "collection": "events"})
    status, body = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 400
    assert [(p["index"], p["key"]) for p in body["problems"]] == [(1, "rowfilter")]
    assert box.file_text() == before


@pytest.mark.parametrize("deny_rule", [{"principal": "sales"}, {"expires_at": "next week"}])
def test_a_deny_that_never_applies_blocks_a_save_that_keeps_it(tmp_path, monkeypatch, deny_rule):
    box = Box(tmp_path, monkeypatch)
    deny = {"effect": "deny", "principal": "role:sales", "actions": ["read"],
            "collection": "contacts", **deny_rule}
    box.write_by_hand(policy(OWN_ROWS, deny))
    status, body = box.call("/permissions/policy", headers=box.admin)
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 400
    body["policy"]["rules"][1].update({"principal": "role:sales"})
    body["policy"]["rules"][1].pop("expires_at", None)
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 200


def test_a_misspelt_rules_key_blocks_a_save_until_the_rules_are_written(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand({"access_mode": "role_based", "rulez": [OWN_ROWS]})
    status, body = box.call("/permissions/policy", headers=box.admin)
    status, refused = box.call("/permissions/policy", "PUT", body["policy"], box.admin)
    assert status == 400 and refused["problems"][0]["key"] == "rulez"
    body["policy"]["rules"] = [OWN_ROWS]
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 200


def test_a_finding_that_does_not_widen_does_not_block_a_save(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    box.write_by_hand(policy({**OWN_ROWS, "effect": "ALLOW"}, {**OWN_ROWS, "principal": "sales"}))
    assert _alerts(box)
    status, body = box.call("/permissions/policy", headers=box.admin)
    status, saved = box.call("/permissions/policy", "PUT", body["policy"], box.admin)
    assert status == 200, saved
