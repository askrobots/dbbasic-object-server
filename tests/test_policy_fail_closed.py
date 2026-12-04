"""DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS: a stored allow whose narrowing
key was dropped grants nothing.

The stored policy file is read leniently (tests/test_policy_strict_save.py):
a misspelt `row_filter` is ignored, so an own-rows allow covers every row,
and the box reports it as a serious finding while still applying it. This
setting, off by default, makes the engine stop applying such a rule:

- OFF (unset, or anything but 1/true/yes/on): every answer is byte for byte
  what it was. Only the finding's words say the rule applies more widely
  than written and name the setting.
- ON: every stored ALLOW rule with a serious finding is treated as absent
  for decisions. It stays in the file and in GET /permissions/policy, and a
  save still has to fix or remove it. Deny rules are untouched in every case.
- ON and the findings cannot be worked out: no policy, the same refusal as
  for a policy file that does not parse.

All through the real HTTP app.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

import object_packages
import object_permission_store
import object_permissions
import object_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_policy_strict_save import OWN_ROWS, PACKAGES_ROOT, REASON, TYPO, Box, policy  # noqa: E402

SETTING = "DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS"
NOT_APPLIED = "this rule is not applied"
APPLIED_WIDELY = ("this rule applies more widely than written; set "
                  "DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS to stop applying it")

SALES_7 = [("x-dbbasic-user-id", "7"), ("x-dbbasic-roles", "sales")]
SALES_8 = [("x-dbbasic-user-id", "8"), ("x-dbbasic-roles", "sales")]
# Correctly written rules that sit beside the mistaken one.
LEADS_OWN = {"effect": "allow", "principal": "role:sales", "actions": ["read"],
             "collection": "leads", "row_filter": {"owner_id": "$user_id"}}
NEWS_PUBLIC = {"effect": "allow", "principal": "public", "actions": ["read"], "collection": "news"}
# The requests every comparison replays: lists and single rows, as the two
# sales users and as nobody.
REQUESTS = [
    ("/collections/contacts/records", SALES_7),
    ("/collections/contacts/records", SALES_8),
    ("/collections/contacts/records", []),
    ("/collections/contacts/records/c1", SALES_7),
    ("/collections/contacts/records/c2", SALES_7),
    ("/collections/leads/records", SALES_7),
    ("/collections/leads/records/l2", SALES_7),
    ("/collections/news/records", []),
]


class FailClosedBox(Box):
    def __init__(self, tmp_path, monkeypatch, setting=None):
        super().__init__(tmp_path, monkeypatch)
        self.monkeypatch = monkeypatch
        self.set(setting)
        self.rows("leads", "id\tname\towner_id\nl1\tLead one\t7\nl2\tLead two\t8\n")
        self.rows("news", "id\ttitle\nn1\tOpen day\n")

    def set(self, setting):
        if setting is None:
            self.monkeypatch.delenv(SETTING, raising=False)
        else:
            self.monkeypatch.setenv(SETTING, setting)

    def rows(self, collection, text):
        path = self.data / "collections" / collection / "records.tsv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def raw(self, path, headers=()):
        """(status, body bytes) exactly as the app sent them."""
        scope_headers = [(b"accept", b"application/json")]
        scope_headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": "GET", "path": path, "query_string": b"",
                 "headers": scope_headers, "client": ("127.0.0.1", 12345)}
        asyncio.run(object_server.app(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        return start["status"], b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body")

    def answers(self, requests=REQUESTS):
        return [self.raw(path, headers) for path, headers in requests]

    def ids(self, collection, headers):
        """The ids a list shows, [] when the list itself is refused."""
        status, body = self.raw(f"/collections/{collection}/records", headers)
        if status == 403:
            return []
        assert status == 200, body
        return sorted(record["id"] for record in json.loads(body)["records"])

    def not_applied(self):
        return [index for index, rule in enumerate(object_permission_store.load_policy(self.data).rules)
                if rule.not_applied]


def _widened(rule=TYPO):
    """The rule as the engine reads it: the misspelt key gone."""
    return {k: v for k, v in rule.items() if k in object_permissions.RULE_KEYS and v is not None}


# ---- the setting itself ------------------------------------------------------


@pytest.mark.parametrize("value,on", [
    (None, False), ("", False), ("0", False), ("false", False), ("off", False), ("no", False),
    ("maybe", False), ("1", True), ("true", True), ("TRUE", True), (" yes ", True), ("on", True),
])
def test_the_setting_is_off_unless_set_to_a_true_value(monkeypatch, value, on):
    if value is None:
        monkeypatch.delenv(SETTING, raising=False)
    else:
        monkeypatch.setenv(SETTING, value)
    assert object_permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV == SETTING
    assert object_permissions.fail_closed_widened_allows() is on


# ---- off: nothing changes ----------------------------------------------------


@pytest.mark.parametrize("setting", [None, "", "false", "0"])
def test_off_every_answer_is_byte_for_byte_what_the_widened_rule_always_gave(
        tmp_path, monkeypatch, setting):
    """The reference is the same box with the rule written as the engine has
    always read the typo (no filter): the old behaviour, spelt out."""
    box = FailClosedBox(tmp_path, monkeypatch, setting)
    box.write_by_hand(policy(TYPO, LEADS_OWN, NEWS_PUBLIC))
    with_typo = box.answers()
    loaded = object_permission_store.load_policy(box.data)
    assert box.not_applied() == []
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]  # still every row, as before

    box.write_by_hand(policy(_widened(), LEADS_OWN, NEWS_PUBLIC))
    assert with_typo == box.answers()
    assert loaded == object_permission_store.load_policy(box.data)
    assert [status for status, _ in with_typo] == [200, 200, 403, 200, 200, 200, 404, 200]


def test_off_the_finding_says_the_rule_applies_more_widely_and_names_the_setting(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand(policy(TYPO))

    status, permissions = box.call("/permissions/status", headers=box.admin)
    [finding] = [f for f in permissions["policy"]["findings"] if f.get("kind") != "warning"]
    assert finding["serious"] is True and finding["applied"] is True
    assert finding["today"] == (
        "the engine ignores this key, so this allow applies to every row, not only the rows "
        f"the filter was meant to pick; {APPLIED_WIDELY}")
    [warning] = [w for w in permissions["warnings"] if "rule 0 key 'rowfilter'" in w]
    assert warning.startswith("Permission policy allows more than written, ") and APPLIED_WIDELY in warning

    status, admin_status = box.call("/admin/status", headers=box.admin)
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert APPLIED_WIDELY in alert and NOT_APPLIED not in alert
    assert "These rules ARE in effect right now" in alert and "Nothing was changed" not in alert
    assert f"set {SETTING} and restart" in alert
    assert REASON not in alert + json.dumps(permissions)


# ---- on: the widened allow grants nothing -------------------------------------


def test_on_the_own_rows_allow_with_a_misspelt_row_filter_grants_nothing(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(TYPO, LEADS_OWN, NEWS_PUBLIC))

    # None of the rows: not the others' (the widening), and not user 7's own
    # either -- the rule is absent, not repaired by guessing what was meant.
    assert box.ids("contacts", SALES_7) == []
    assert box.ids("contacts", SALES_8) == []
    assert box.raw("/collections/contacts/records", SALES_7)[0] == 403
    assert box.raw("/collections/contacts/records/c2", SALES_7)[0] in (403, 404)
    assert box.not_applied() == [0]

    # Correctly written rules in the same policy still grant, filter and all.
    assert box.ids("leads", SALES_7) == ["l1"]
    assert box.ids("leads", SALES_8) == ["l2"]
    assert box.ids("news", []) == ["n1"]


def test_on_the_answers_are_those_of_a_policy_without_the_rule(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "on")
    box.write_by_hand(policy(LEADS_OWN, TYPO, NEWS_PUBLIC))
    stopped = box.answers()
    box.write_by_hand(policy(LEADS_OWN, NEWS_PUBLIC))
    assert stopped == box.answers()


@pytest.mark.parametrize("mistake,request_path", [
    ({"effect": "allow", "principal": "role:sales", "actions": ["read"], "colection": "leads"},
     "/collections/contacts/records"),
    ({"effect": "allow", "principal": "role:sales", "actions": ["read"], "collection": None},
     "/collections/contacts/records"),
    ({"effect": "allow", "principal": "role:sales", "actions": ["read"], "collection": "contacts",
      "expires_at": None}, "/collections/contacts/records"),
    ({"effect": "allow", "principal": "role:sales", "actions": ["read"], "collection": "contacts",
      "denied_feilds": ["name"]}, "/collections/contacts/records"),
], ids=["misspelt-collection", "null-collection", "null-expires_at", "misspelt-denied_fields"])
def test_on_every_other_serious_allow_finding_stops_its_rule_too(
        tmp_path, monkeypatch, mistake, request_path):
    box = FailClosedBox(tmp_path, monkeypatch, None)
    box.write_by_hand(policy(mistake, NEWS_PUBLIC))
    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert finding["serious"] is True and finding["applied"] is True
    assert box.raw(request_path, SALES_7)[0] == 200  # applied, widely, while off

    box.set("1")
    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert finding["serious"] is True and finding["applied"] is False
    assert box.raw(request_path, SALES_7)[0] == 403
    assert box.ids("news", []) == ["n1"]


def test_on_a_mistake_that_is_not_serious_leaves_its_allow_applied(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy({**OWN_ROWS, "effect": "ALLOW"}))
    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert finding["serious"] is False and "applied" not in finding
    assert finding["today"] == "read as 'allow'"
    assert box.ids("contacts", SALES_7) == ["c1"] and box.not_applied() == []


def test_on_the_finding_the_alert_and_the_status_say_the_rule_is_not_applied(tmp_path, monkeypatch, capsys):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(NEWS_PUBLIC, {**TYPO, "package": "app-contacts"}))

    status, permissions = box.call("/permissions/status", headers=box.admin)
    [finding] = [f for f in permissions["policy"]["findings"] if f.get("kind") != "warning"]
    assert (finding["index"], finding["package"], finding["key"]) == (1, "app-contacts", "rowfilter")
    assert finding["serious"] is True and finding["applied"] is False
    assert finding["today"] == (
        "the engine ignores this key, so this allow would apply to every row, not only the rows "
        f"the filter was meant to pick; {NOT_APPLIED}")
    assert finding["fix"] == "rename it to 'row_filter' and save the policy"
    [warning] = [w for w in permissions["warnings"] if "key 'rowfilter'" in w]
    assert NOT_APPLIED in warning and "Permission policy allows more than written" not in warning

    status, admin_status = box.call("/admin/status", headers=box.admin)
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert "rule 1 (package app-contacts) key 'rowfilter'" in alert
    assert NOT_APPLIED in alert and "set DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS to stop" not in alert
    assert "1 allow rule(s) named here are not applied" in alert
    assert "the box decides as it did" not in alert

    status, unshipped = box.call("/permissions/unshipped", headers=box.admin)
    assert unshipped["findings"] == [finding]

    object_server._note_policy_findings()
    assert NOT_APPLIED in capsys.readouterr().err
    assert REASON not in alert + json.dumps(permissions["warnings"]) + json.dumps(finding)


def test_on_the_rule_stays_in_the_file_and_must_still_be_fixed_to_grant(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(NEWS_PUBLIC, TYPO))
    before = box.file_text()

    # GET still shows the rule (as the engine reads it), so it can be fixed.
    status, body = box.call("/permissions/policy", headers=box.admin)
    produced = body["policy"]
    assert status == 200 and len(produced["rules"]) == 2
    assert "not_applied" not in json.dumps(produced)

    # Saving it back unfixed is refused, as with the setting off.
    status, refused = box.call("/permissions/policy", "PUT", produced, box.admin)
    assert status == 400 and refused["problems"][0]["key"] == "rowfilter"
    assert NOT_APPLIED in refused["error"]
    assert box.file_text() == before and box.ids("contacts", SALES_7) == []

    # Fixed, it grants what was written.
    produced["rules"][1]["row_filter"] = {"owner_id": "$user_id"}
    assert box.call("/permissions/policy", "PUT", produced, box.admin)[0] == 200
    assert box.ids("contacts", SALES_7) == ["c1"] and box.not_applied() == []
    assert object_permission_store.stored_policy_findings(box.data) == []


def test_the_setting_is_read_on_every_load_not_remembered_with_the_policy(tmp_path, monkeypatch):
    import time

    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand(policy(TYPO))
    time.sleep(object_permission_store._POLICY_CACHE_RACY_NS / 1e9 + 0.03)  # let the read be kept
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]
    box.set("true")
    assert box.ids("contacts", SALES_7) == []
    assert box.ids("contacts", SALES_7) == []
    box.set("false")
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]


# ---- deny rules are untouched in every case -----------------------------------


@pytest.mark.parametrize("deny_rule,key,seen", [
    # A deny that never applies (serious): stays off, on and off.
    ({"principal": "sales"}, "principal", ["c1", "c2"]),
    ({"expires_at": "next week"}, "expires_at", ["c1", "c2"]),
    ({"row_filter": {"owner_id": "$userid"}}, "row_filter", ["c1", "c2"]),
    # A deny whose narrowing key was dropped: applies to every row, on and off.
    ({"rowfilter": {"owner_id": "8"}}, "rowfilter", []),
    ({"collection": None}, "collection", []),
], ids=["principal", "expires_at", "row_filter", "misspelt-row_filter", "null-collection"])
def test_a_deny_with_a_finding_behaves_the_same_on_and_off(tmp_path, monkeypatch, deny_rule, key, seen):
    grant = {k: v for k, v in OWN_ROWS.items() if k != "row_filter"}  # every row, as written
    deny = {"effect": "deny", "principal": "role:sales", "actions": ["read"],
            "collection": "contacts", **deny_rule}
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand(policy(grant, deny, LEADS_OWN, NEWS_PUBLIC))

    off = box.answers()
    findings_off = object_permission_store.stored_policy_findings(box.data)
    assert box.ids("contacts", SALES_7) == seen
    box.set("true")
    assert box.answers() == off
    assert box.ids("contacts", SALES_7) == seen
    assert box.not_applied() == []

    # The finding reads the same too: nothing about a deny depends on the setting.
    [finding] = findings_off
    assert (finding["index"], finding["key"]) == (1, key) and "applied" not in finding
    assert object_permission_store.stored_policy_findings(box.data) == findings_off
    assert NOT_APPLIED not in finding["today"] and SETTING not in finding["today"]


def test_on_a_serious_deny_beside_a_widened_allow_only_the_allow_is_stopped(tmp_path, monkeypatch):
    deny = {"effect": "deny", "principal": "sales", "actions": ["read"], "collection": "leads"}
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(TYPO, deny, LEADS_OWN))
    assert box.not_applied() == [0]
    assert box.ids("contacts", SALES_7) == []
    assert box.ids("leads", SALES_7) == ["l1"]  # the deny matches nobody, as always
    by_index = {f["index"]: f for f in object_permission_store.stored_policy_findings(box.data)}
    assert by_index[0]["applied"] is False and "applied" not in by_index[1]


# ---- package rules installed the normal way -----------------------------------


def _install_notes(box):
    pending = ["app-notes", "app-projects", "app-views"]
    while pending:  # dependencies first: retry until nothing more installs
        installed = []
        for package_id in pending:
            try:
                object_packages.install_package(package_id, root=PACKAGES_ROOT, base_dir=box.data,
                                                object_roots=[box.objects])
            except object_packages.PackageInstallError:
                continue
            installed.append(package_id)
        assert installed, f"these packages do not install: {pending}"
        pending = [package_id for package_id in pending if package_id not in installed]


def _notes_box(tmp_path, monkeypatch, setting):
    box = FailClosedBox(tmp_path, monkeypatch, setting)
    object_permission_store.replace_policy(object_permission_store.starter_policy_payload(), box.data)
    _install_notes(box)
    return box


NOTE_REQUESTS = [
    ("/collections/notes/records", [("x-dbbasic-user-id", "7")]),
    ("/collections/notes/records", [("x-dbbasic-user-id", "8")]),
    ("/collections/notes/records", []),
    ("/collections/projects/records", [("x-dbbasic-user-id", "7")]),
]


def test_package_rules_installed_the_normal_way_are_unaffected(tmp_path, monkeypatch):
    off = _notes_box(tmp_path / "off", monkeypatch, None)
    off_file = off.file_text()
    off_answers = off.answers(NOTE_REQUESTS)
    assert object_permission_store.stored_policy_findings(off.data) == []
    assert off_answers[0][0] == 200  # a signed-in user reaches their notes
    off.set("true")  # the same box, switched on: the same bytes
    assert off.answers(NOTE_REQUESTS) == off_answers and off.not_applied() == []

    on = _notes_box(tmp_path / "on", monkeypatch, "true")  # installed while on
    assert on.file_text() == off_file  # the installer writes the same policy
    assert object_permission_store.stored_policy_findings(on.data) == []
    assert on.not_applied() == []
    stored = json.loads(on.file_text())
    assert {"app-notes", "app-projects"} <= {rule.get("package") for rule in stored["rules"]}
    assert [status for status, _ in on.answers(NOTE_REQUESTS)] == [status for status, _ in off_answers]


def test_on_an_install_beside_a_stopped_rule_keeps_it_in_the_file_and_stopped(tmp_path, monkeypatch):
    """The installer loads the policy, adds its rules and saves: the stopped
    rule must come through that neither lost nor switched back on."""
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(TYPO, NEWS_PUBLIC))
    _install_notes(box)
    stored = json.loads(box.file_text())
    assert len(stored["rules"]) > 2
    # Written back as the file held it, misspelt key and all: written as the
    # engine reads it, the finding would be gone and the rule back on.
    assert stored["rules"][0] == TYPO
    [finding] = object_permission_store.stored_policy_findings(box.data)
    assert (finding["index"], finding["key"], finding["applied"]) == (0, "rowfilter", False)
    assert box.not_applied() == [0]
    assert box.ids("contacts", SALES_7) == []
    assert box.ids("news", []) == ["n1"]
    assert box.raw("/collections/notes/records", [("x-dbbasic-user-id", "7")])[0] == 200

    # Installing again (the retraction pass and the merge both run) leaves it alone.
    object_packages.install_package("app-notes", root=PACKAGES_ROOT, base_dir=box.data,
                                    object_roots=[box.objects], allow_replace=True)
    assert json.loads(box.file_text())["rules"][0] == TYPO
    assert box.ids("contacts", SALES_7) == []


def test_a_stopped_rule_whose_stored_form_is_gone_is_not_saved_as_applied(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    box.write_by_hand(policy(TYPO, NEWS_PUBLIC))
    loaded = object_permission_store.load_policy(box.data)
    assert loaded.rules[0].not_applied
    box.write_by_hand(policy(NEWS_PUBLIC))  # the file changed under the holder of `loaded`
    before = box.file_text()
    with pytest.raises(ValueError, match="not saved"):
        object_permission_store.save_policy(loaded, box.data)
    assert box.file_text() == before


def test_off_an_install_keeps_the_stored_mistake_its_finding_and_every_decision(tmp_path, monkeypatch):
    """A package install loads the policy, adds its rules and saves. It used
    to write the typo'd rule back as the engine reads it: the misspelt key
    gone, the finding and alert gone, the rule now simply "an allow on every
    row". It is written back as the file held it, so the engine reads it as
    it did and the report survives."""
    box = FailClosedBox(tmp_path, monkeypatch)
    deny = {"effect": "deny", "principal": "sales", "actions": ["read"], "collection": "leads"}
    box.write_by_hand(policy(TYPO, deny, LEADS_OWN, NEWS_PUBLIC))
    before = box.answers()
    findings = object_permission_store.stored_policy_findings(box.data)
    assert sorted((f["index"], f["key"], f["serious"]) for f in findings) == [
        (0, "rowfilter", True), (1, "principal", True)]
    loaded = object_permission_store.load_policy(box.data).rules[:4]

    _install_notes(box)

    assert box.answers() == before  # byte for byte
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]  # still every row: off changes no decision
    stored = json.loads(box.file_text())
    assert len(stored["rules"]) > 4
    assert stored["rules"][0] == TYPO and stored["rules"][1] == deny
    assert object_permission_store.load_policy(box.data).rules[:4] == loaded
    assert object_permission_store.stored_policy_findings(box.data) == findings
    status, admin_status = box.call("/admin/status", headers=box.admin)
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert "rule 0 key 'rowfilter'" in alert and APPLIED_WIDELY in alert
    assert box.raw("/collections/notes/records", [("x-dbbasic-user-id", "7")])[0] == 200

    # A second pass (retraction and merge both run) changes nothing more.
    object_packages.install_package("app-notes", root=PACKAGES_ROOT, base_dir=box.data,
                                    object_roots=[box.objects], allow_replace=True)
    assert json.loads(box.file_text())["rules"][0] == TYPO
    assert box.answers() == before

    # And the operator can still fix it: their own save is written as given.
    status, body = box.call("/permissions/policy", headers=box.admin)
    body["policy"]["rules"][0]["row_filter"] = {"owner_id": "$user_id"}
    body["policy"]["rules"][1]["principal"] = "role:nobody"
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 200
    assert object_permission_store.stored_policy_findings(box.data) == []
    assert box.ids("contacts", SALES_7) == ["c1"]


def test_off_a_policy_without_a_stored_mistake_is_saved_as_it_always_was(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand(policy({**OWN_ROWS, "effect": "ALLOW"}, NEWS_PUBLIC))  # not serious
    loaded = object_permission_store.load_policy(box.data)
    object_permission_store.save_policy(loaded, box.data)
    assert json.loads(box.file_text()) == object_permissions.policy_to_dict(loaded)


def test_a_written_twin_of_a_stored_mistake_is_not_given_the_mistake(tmp_path, monkeypatch):
    """One stored rule with the typo, one written the wide way on purpose:
    only one rule gets the stored form back."""
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand(policy(_widened(), TYPO))
    object_permission_store.save_policy(object_permission_store.load_policy(box.data), box.data)
    rules = json.loads(box.file_text())["rules"]
    assert [("rowfilter" in rule) for rule in rules].count(True) == 1 and len(rules) == 2
    assert len(object_permission_store.stored_policy_findings(box.data)) == 1


@pytest.mark.parametrize("setting", [None, "true"])
def test_an_install_keeps_a_misspelt_policy_key_its_finding_and_every_decision(tmp_path, monkeypatch, setting):
    """`rulez` and `admin_role` are keys the engine ignores, so the loaded
    policy does not carry them and an install used to write the file without
    them: the finding and its alert vanished. They are written back as the
    file held them; the engine goes on ignoring them."""
    box = FailClosedBox(tmp_path, monkeypatch, setting)
    box.write_by_hand({"access_mode": "role_based", "rulez": [OWN_ROWS], "admin_role": ["boss"],
                       "rules": [LEADS_OWN, NEWS_PUBLIC]})
    before = box.answers()
    findings = object_permission_store.stored_policy_findings(box.data)
    assert sorted((f["index"], f["key"], f["serious"]) for f in findings) == [
        (None, "admin_role", True), (None, "rulez", True)]
    loaded = object_permission_store.load_policy(box.data)

    _install_notes(box)

    assert box.answers() == before  # byte for byte
    stored = json.loads(box.file_text())
    assert stored["rulez"] == [OWN_ROWS] and stored["admin_role"] == ["boss"]
    assert len(stored["rules"]) > 2
    after = object_permission_store.load_policy(box.data)
    assert after.rules[:2] == loaded.rules and after.admin_roles == loaded.admin_roles
    kept = object_permission_store.stored_policy_findings(box.data)  # in the file's (now sorted) key order
    assert sorted(kept, key=lambda f: f["key"]) == sorted(findings, key=lambda f: f["key"])
    status, admin_status = box.call("/admin/status", headers=box.admin)
    [alert] = [a for a in admin_status["alerts"] if "Permission policy file has" in a]
    assert "'rulez'" in alert and "'admin_role'" in alert

    # A second pass (retraction and merge both run) changes nothing more.
    object_packages.install_package("app-notes", root=PACKAGES_ROOT, base_dir=box.data,
                                    object_roots=[box.objects], allow_replace=True)
    again = json.loads(box.file_text())
    assert again["rulez"] == [OWN_ROWS] and again["admin_role"] == ["boss"]
    assert box.answers() == before

    # The operator's own save is written as given: nothing is carried over,
    # and it is still refused until it writes what the keys were meant as.
    status, body = box.call("/permissions/policy", headers=box.admin)
    assert "rulez" not in body["policy"]
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 400
    assert json.loads(box.file_text()) == again
    body["policy"]["rules"].append(OWN_ROWS)
    body["policy"]["admin_roles"] = ["boss"]
    assert box.call("/permissions/policy", "PUT", body["policy"], box.admin)[0] == 200
    fixed = json.loads(box.file_text())
    assert "rulez" not in fixed and "admin_role" not in fixed
    assert object_permission_store.stored_policy_findings(box.data) == []


def test_an_unknown_policy_key_that_is_not_serious_is_dropped_as_it_always_was(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand({**policy(NEWS_PUBLIC), "comment": "written by hand", "rulez": [OWN_ROWS]})
    assert sorted((f["key"], f["serious"]) for f in object_permission_store.stored_policy_findings(box.data)) == [
        ("comment", False), ("rulez", True)]
    loaded = object_permission_store.load_policy(box.data)
    object_permission_store.save_policy(loaded, box.data)
    assert json.loads(box.file_text()) == {**object_permissions.policy_to_dict(loaded), "rulez": [OWN_ROWS]}

    box.write_by_hand({**policy(NEWS_PUBLIC), "comment": "written by hand"})
    object_permission_store.save_policy(loaded, box.data)
    assert json.loads(box.file_text()) == object_permissions.policy_to_dict(loaded)


def test_a_save_that_is_the_operators_own_does_not_carry_a_policy_key_over(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch)
    box.write_by_hand({"access_mode": "role_based", "rulez": [OWN_ROWS]})
    loaded = object_permission_store.load_policy(box.data)
    object_permission_store.save_policy(loaded, box.data, keep_stored_mistakes=False)
    assert json.loads(box.file_text()) == object_permissions.policy_to_dict(loaded)


# ---- on, and the findings cannot be worked out: no policy ---------------------


def test_on_findings_that_cannot_be_computed_fail_closed_like_an_unreadable_policy(tmp_path, monkeypatch):
    box = FailClosedBox(tmp_path, monkeypatch, "true")
    path = object_permission_store.policy_path(box.data)
    box.write_by_hand(policy(TYPO, LEADS_OWN, NEWS_PUBLIC))
    path.write_text("{not json")  # what the engine already does with no usable policy
    with pytest.raises(ValueError):
        object_permission_store.load_policy(box.data)
    unreadable = box.answers()
    assert all(status != 200 for status, _ in unreadable)

    box.write_by_hand(policy(TYPO, LEADS_OWN, NEWS_PUBLIC))

    def boom(*args, **kwargs):
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(object_permissions, "policy_declaration_problems", boom)
    with pytest.raises(ValueError, match="could not be checked for allow rules"):
        object_permission_store.load_policy(box.data)
    # The same answers, byte for byte: no new failure mode, nobody served on a guess.
    assert box.answers() == unreadable

    # With the setting off the findings are not consulted for a decision.
    box.set(None)
    assert box.ids("contacts", SALES_7) == ["c1", "c2"]
    assert box.ids("leads", SALES_7) == ["l1"]
