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
    object_permission_store.replace_policy(copy.deepcopy(payload), tmp_path)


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


# Rules an older box may hold that today's check refuses. None is something
# the operator writes in this save, so none may refuse it.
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
    {"effect": "deny", "principal": "registered", "actions": ["delete"], "collection": "posts",
     "expires_at": "end of season"},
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
