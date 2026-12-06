"""POST /permissions/why: the operator asks why a person would be allowed
or refused, and only the operator may ask (DRON owner decision A7).

The engine could trace its decisions since step 1 of DRON; nothing served
the trace. It names rules, the principals they are written for, other
people's roles and whether a row matched a filter, so the owner decided the
answer is administrator-only: nobody else may ask it, about anyone,
themselves included. The route also must never write, never run a hook,
never show a row's values, and never disagree with the decision the box
actually makes -- an explanation that says "allowed" where the box refuses
is worse than none. Design: docs/permissions-model.md, "Asking why".
"""
from __future__ import annotations

import dataclasses
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_api_keys
import object_device_tokens
import object_identity
import object_permission_store
import object_permission_why
import object_permissions
import object_records
import object_server
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_object_server import raw_request, request, write_records, write_source  # noqa: E402

TOKEN = "w" * 32
ADMIN = [("authorization", f"Token {TOKEN}")]
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

# Values that must never appear in an answer: the route names fields, not
# what they hold.
SECRET_NOTE = "NOTE-VALUE-7f3a"
SECRET_COST = "COST-VALUE-91c2"

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {"effect": "require", "principal": "registered", "actions": ["read", "update"],
         "collection": "invoices", "row_filter": {"account_id": "$account_id"},
         "reason": "each customer sees their own account's invoices"},
        {"effect": "deny", "principal": "role:blocked", "actions": ["read"],
         "collection": "invoices", "reason": "blocked people read no invoices"},
        {"effect": "allow", "principal": "registered", "actions": ["read", "update"],
         "collection": "invoices", "denied_fields": ["internal_notes"],
         "reason": "customers read invoices without the internal notes"},
        {"effect": "allow", "principal": "role:support", "actions": ["read"],
         "collection": "invoices", "fields": ["id", "total", "internal_notes"],
         "reason": "support reads notes"},
    ],
}

INVOICES_SCHEMA = {
    "fields": [
        {"name": "id"},
        {"name": "account_id"},
        {"name": "total"},
        {"name": "status", "permissions": {"default": "read", "role:finance": "edit"}},
        {"name": "internal_notes"},
        {"name": "cost", "permissions": {"default": "hidden", "role:finance": "read"}},
    ],
    "hooks": {"before_write": "hook_invoices"},
}

HOOK_SOURCE = """
import os
def _mark(*args, **kwargs):
    with open(os.environ["WHY_HOOK_MARKER"], "a") as handle:
        handle.write("ran\\n")
    return {}
BEFORE_WRITE = GET = POST = EVENT = _mark
"""


@pytest.fixture
def box(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    objects = tmp_path / "objects"
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects))
    for name in (
        object_server.PERMISSION_AUDIT_ENV,
        object_server.PERMISSION_TRUST_HEADERS_ENV,
        object_server.SESSION_LOGIN_ENV,
        object_server.SESSION_LOGIN_TOKEN_ENV,
        object_server.PASSWORD_LOGIN_ENV,
        object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV,
        object_server.SESSION_ADMIN_GATES_ENV,
        "DBBASIC_IDENTITY_VERIFY_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    # Reactions on, so a hook or handler that the route ran would run.
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    monkeypatch.setenv("WHY_HOOK_MARKER", str(tmp_path / "hook-ran"))
    object_permission_store.replace_policy(POLICY, base_dir=data_dir)
    schemas = data_dir / "schemas"
    schemas.mkdir(parents=True, exist_ok=True)
    (schemas / "invoices.json").write_text(json.dumps(INVOICES_SCHEMA))
    write_records(
        data_dir, "invoices",
        "id\taccount_id\ttotal\tstatus\tinternal_notes\tcost\n"
        f"inv1\tacme\t120\topen\t{SECRET_NOTE}\t{SECRET_COST}\n"
        f"inv2\tglobex\t75\topen\t{SECRET_NOTE}\t{SECRET_COST}\n",
    )
    write_records(data_dir, "notes", "id\towner_id\ttext\nn1\talice\thello\n")
    write_source(objects / "hook_invoices.py", HOOK_SOURCE)
    object_identity.create_account({"account_id": "acme", "name": "Acme"}, base_dir=data_dir)
    for user_id, roles in (("alice", []), ("bob", ["blocked"]), ("sam", ["support"]),
                           ("root", ["admin"]), ("mia", ["manager"])):
        object_identity.create_user(
            {"user_id": user_id, "email": f"{user_id}@example.org", "roles": roles,
             **({"account_id": "acme"} if user_id != "root" else {})},
            base_dir=data_dir)
    object_permission_store._POLICY_CACHE.clear()
    return data_dir


def why(body, headers=ADMIN):
    status, _, payload = request("/permissions/why", method="POST",
                                 body=json.dumps(body).encode(), headers=headers)
    return status, payload


def _session(data_dir, user_id):
    return object_identity.create_session({"user_id": user_id}, base_dir=data_dir)["token"]


# --- the admin's answer -------------------------------------------------------------


def test_an_allowed_read_names_the_deciding_rule_and_what_was_passed_over(box):
    status, answer = why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv1"})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is True
    assert answer["decided_by"] == "allow"
    rules = object_permission_store.load_policy(box).rules
    assert answer["rule"]["index"] == 2
    assert answer["rule"]["id"] == object_permissions.rule_id(rules[2])
    assert answer["rule"]["rule"]["denied_fields"] == ["internal_notes"]
    assert answer["subject"] == {**answer["subject"], "user_id": "alice", "account_id": "acme",
                                 "from": "identity_store"}
    assert answer["identity"]["usable"] is True
    # the require fence was met, the deny passed over because alice is not blocked
    assert answer["require"]["consulted"] is True
    assert answer["require"]["fences"] == [
        {"rule_id": object_permissions.rule_id(rules[0]), "rule_index": 0,
         "outcome": "met", "why": "row_filter_holds"}]
    assert {"step": "deny", "rule_id": object_permissions.rule_id(rules[1]), "rule_index": 1,
            "why": "principal"} in answer["misses"]
    assert [s["step"] for s in answer["trace"]["steps"]] == ["admin", "deny", "require",
                                                             "access_mode", "allow"]
    assert answer["record"] == {"id": "inv1", "found": True,
                                "field_names": ["account_id", "cost", "id", "internal_notes",
                                                "status", "total"]}
    assert answer["enforcement"] == {**answer["enforcement"], "mode": "enforced", "applied": True}


def test_a_deny_is_named_as_what_refused(box):
    status, answer = why({"user": "bob", "action": "read", "collection": "invoices", "id": "inv1"})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is False
    assert answer["decided_by"] == "deny"
    assert answer["rule"]["index"] == 1
    assert answer["rule"]["rule"]["principal"] == "role:blocked"
    # the deny decided before the fence was reached
    assert answer["require"] == {"consulted": False, "outcome": None, "fences": []}


def test_a_require_fence_names_itself_when_the_row_is_outside_it(box):
    status, answer = why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv2"})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is False
    assert answer["decided_by"] == "require"
    assert answer["rule"]["index"] == 0
    assert answer["require"]["outcome"] == "refused"
    assert answer["require"]["fences"][-1]["outcome"] == "refused"
    assert all(f["outcome"] == "refused" for f in answer["fields"])


def test_the_owner_fallback_is_named_when_it_grants(box):
    status, answer = why({"user": "alice", "action": "update", "collection": "notes", "id": "n1"})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is True
    assert answer["decided_by"] == "owner_fallback"
    assert answer["rule"] is None


def test_a_refusal_no_rule_decided_says_the_access_mode_refused_and_lists_the_misses(box):
    status, answer = why({"user": "alice", "action": "delete", "collection": "invoices", "id": "inv1"})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is False
    assert answer["decided_by"] == "access_mode"
    assert answer["rule"] is None
    steps = {s["step"]: s for s in answer["trace"]["steps"]}
    assert steps["access_mode"]["outcome"] == "refused"
    assert steps["owner_fallback"]["outcome"] == "passed"
    # the read/update rules are about other actions: counted, not listed
    assert steps["allow"]["unrelated"] >= 2
    assert not any(m["step"] == "allow" for m in answer["misses"])


def test_field_outcomes_name_rule_lists_and_schema_levels_without_values(box):
    status, answer = why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv1"})
    assert status == 200
    fields = {f["name"]: f for f in answer["fields"]}
    assert fields["total"]["outcome"] == "shown"
    assert fields["internal_notes"]["rule_lists"] == "withheld_by_name"
    assert fields["internal_notes"]["outcome"] == "hidden"
    assert fields["cost"]["rule_lists"] == "allowed"
    assert fields["cost"]["schema"]["level"] == "hidden"
    assert fields["cost"]["schema"]["combined_by"] == "default"
    assert fields["cost"]["outcome"] == "hidden"
    text = json.dumps(answer)
    assert SECRET_NOTE not in text and SECRET_COST not in text and "120" not in text

    # support's allow-list: listed fields shown, the rest not listed
    status, answer = why({"user": "sam", "action": "read", "collection": "invoices", "id": "inv1",
                          "fields": ["internal_notes", "status"]})
    fields = {f["name"]: f for f in answer["fields"]}
    # legacy: the FIRST matching allow (registered, which withholds the notes) decides
    assert answer["rule"]["index"] == 2
    assert fields["internal_notes"]["outcome"] == "hidden"
    assert [f["name"] for f in answer["fields"]] == ["internal_notes", "status"]

    # a write: the schema's read level refuses the key
    status, answer = why({"user": "alice", "action": "update", "collection": "invoices", "id": "inv1",
                          "fields": ["status", "total"]})
    fields = {f["name"]: f for f in answer["fields"]}
    assert fields["status"]["outcome"] == "refused"
    assert fields["status"]["schema"]["level"] == "read"
    assert fields["total"]["outcome"] == "may_send"


def test_an_explicit_subject_is_decided_as_given(box):
    status, answer = why({"subject": {"user_id": "zed", "account_id": "acme", "roles": ["finance"]},
                          "action": "read", "collection": "invoices", "id": "inv1",
                          "fields": ["cost"]})
    assert status == 200, answer
    assert answer["subject"]["from"] == "request" and "identity" not in answer
    assert answer["fields"][0]["schema"]["matched"] == [{"principal": "role:finance", "level": "read"}]
    assert answer["fields"][0]["outcome"] == "shown"
    status, answer = why({"subject": {}, "action": "read", "collection": "invoices"})
    assert status == 200 and answer["decision"]["allowed"] is False
    assert answer["subject"]["authenticated"] is False


def test_an_unknown_user_is_404_and_a_disabled_one_is_explained_with_a_warning(box):
    status, answer = why({"user": "nobody", "action": "read", "collection": "invoices"})
    assert status == 404 and answer["code"] == "user_not_found"
    object_identity.set_user_status("bob", "disabled", base_dir=box)
    status, answer = why({"user": "bob", "action": "read", "collection": "invoices"})
    assert status == 200
    assert answer["identity"]["usable"] is False
    assert answer["identity"]["refused_because"]


def test_a_user_resolves_to_the_subject_a_live_session_of_theirs_carries(box):
    """`user` must be asked about as their own session would be decided:
    their account's subscriptions merged with their own, their project
    grants and their record shares. Leaving any out explains a different
    person (a `subscription:` or `$shared_records` rule would read as
    refused where the box allows)."""
    object_identity.set_account_subscriptions("acme", ["pro"], actor="test", actor_method="test",
                                              base_dir=box)
    object_identity.create_user({"user_id": "cara", "email": "cara@example.org",
                                 "account_id": "acme", "roles": ["support"],
                                 "subscriptions": ["beta"]}, base_dir=box)
    write_records(box, "projects", "id\towner_id\tname\np-own\tcara\tmine\n")
    write_records(box, "project_access", "id\tproject_id\tuser_id\tpermission\n"
                  "g1\tp-read\tcara\tread\ng2\tp-write\tcara\twrite\n")
    write_records(box, "record_shares", "id\tcollection\trecord_id\tuser_id\tpermission\n"
                  "s1\tinvoices\tinv2\tcara\tread\n")
    token = _session(box, "cara")
    live = object_server._permission_subject({"authorization": f"Bearer {token}"})
    resolved, identity = object_server._why_subject_for_user("cara")
    assert resolved == live
    assert identity["usable"] is True
    # and the answer shows it
    status, answer = why({"user": "cara", "action": "read", "collection": "invoices"})
    assert status == 200, answer
    subject = answer["subject"]
    assert sorted(subject["subscriptions"]) == ["beta", "pro"]
    assert sorted(subject["project_ids"]) == ["p-read", "p-write"]
    assert subject["owned_project_ids"] == ["p-own"]
    assert subject["writable_project_ids"] == ["p-write"]
    assert subject["shared_records"] == {"invoices": ["inv2"]}


def test_a_user_answer_carries_the_credential_caveats_and_a_subject_answer_does_not(box):
    status, answer = why({"user": "alice", "action": "read", "collection": "invoices"})
    assert status == 200
    caveats = " ".join(answer["caveats"])
    assert "explicit roles or subscriptions" in caveats
    assert "API key" in caveats and "subscription:" in caveats
    status, answer = why({"subject": {"user_id": "alice"}, "action": "read", "collection": "invoices"})
    assert status == 200 and "caveats" not in answer


def test_set_on_create_lets_a_read_field_be_sent_on_create_only(box):
    """A field at level `read` with `set_on_create: true` may be sent by whoever
    may create the row, once; an update is held to `read` (denied_write_fields)."""
    schema = json.loads((box / "schemas" / "invoices.json").read_text())
    schema["fields"].append({"name": "number", "permissions": {"default": "read"},
                             "set_on_create": True})
    (box / "schemas" / "invoices.json").write_text(json.dumps(schema))
    policy = json.loads(json.dumps(POLICY))
    policy["rules"].append({"effect": "allow", "principal": "registered", "actions": ["create"],
                            "collection": "invoices", "reason": "customers raise invoices"})
    object_permission_store.replace_policy(policy, base_dir=box)
    object_permission_store._POLICY_CACHE.clear()
    status, answer = why({"user": "alice", "action": "create", "collection": "invoices",
                          "fields": ["number", "status"]})
    assert status == 200, answer
    assert answer["decision"]["allowed"] is True
    fields = {f["name"]: f for f in answer["fields"]}
    assert fields["number"]["schema"]["set_on_create"] is True
    assert fields["number"]["outcome"] == "may_send"
    assert "set_on_create" in fields["number"]["because"]
    assert fields["status"]["outcome"] == "refused"      # read, without the flag
    status, answer = why({"user": "alice", "action": "update", "collection": "invoices", "id": "inv1",
                          "fields": ["number"]})
    assert answer["fields"][0]["outcome"] == "refused"


def test_bad_requests_are_400(box):
    for body in (
        {"action": "read", "collection": "invoices"},                      # no subject
        {"user": "alice", "subject": {}, "action": "read", "collection": "invoices"},
        {"user": "alice", "action": "fly", "collection": "invoices"},
        {"user": "alice", "action": "read"},
        {"user": "alice", "action": "read", "collection": "invoices", "fields": "total"},
        {"user": "alice", "action": "read", "collection": "invoices", "record": {"id": "x"}},
    ):
        assert why(body)[0] == 400, body
    status, answer = why({"user": "alice", "action": "read", "collection": "invoices", "id": "nope"})
    assert status == 404
    assert raw_request("/permissions/why", headers=ADMIN)[0] == 405


def test_with_enforcement_off_it_says_what_the_policy_would_decide(box, monkeypatch):
    _, enforced = why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv2"})
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV)
    status, off = why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv2"})
    assert status == 200, off
    assert off["enforcement"]["mode"] == "off" and off["enforcement"]["applied"] is False
    assert "would decide" in off["enforcement"]["note"]
    assert off["decision"] == enforced["decision"]
    assert off["trace"] == enforced["trace"]


def test_dron_1_field_levels_take_hidden_first_then_the_highest(monkeypatch):
    """A stored dron-1 policy is refused (below); the field half is decided
    through the engine's test switch, on a policy built in code."""
    monkeypatch.setattr(object_permissions, "_COMBINING_PREVIEW",
                        frozenset({object_permissions.COMBINING_DRON_1}))
    policy = PermissionPolicy(access_mode="role_based", combining=object_permissions.COMBINING_DRON_1,
                              rules=(PermissionRule.allow("registered", ["read"], collection="c",
                                                          fields=["a"]),
                                     PermissionRule.allow("role:x", ["read"], collection="c",
                                                          fields=["b"])))
    schema = {"a": {"name": "a", "permissions": {"owner": "edit", "role:x": "read"}},
              "b": {"name": "b", "permissions": {"role:x": "read", "role:y": "hidden"}}}
    subject = PermissionSubject(user_id="u", roles=("x", "y"))
    answer = object_permission_why.explain(
        subject, "read", policy=policy, collection="c", record={"id": "1", "owner_id": "u"},
        field_names=["a", "b"], schema_fields=schema)
    assert answer["combining"] == "dron-1"
    assert len(answer["trace"]["field_rules"]) == 2
    fields = {f["name"]: f for f in answer["fields"]}
    assert fields["a"]["schema"]["level"] == "edit"
    assert fields["a"]["schema"]["combined_by"].startswith("dron-1")
    assert fields["a"]["outcome"] == "shown"
    assert fields["b"]["rule_lists"] == "allowed"          # union of both rules' lists
    assert fields["b"]["schema"]["level"] == "hidden"      # hidden wins
    assert fields["b"]["outcome"] == "hidden"


# --- only the operator may ask ------------------------------------------------------


def _non_admin_forms(data_dir, monkeypatch):
    alice = _session(data_dir, "alice")
    _, api_key = object_api_keys.create_api_key("alice", "script", base_dir=data_dir)
    _, device, _ = object_device_tokens.issue_token("den.example.net", "alice", base_dir=data_dir)
    root = _session(data_dir, "root")
    mia = _session(data_dir, "mia")
    return {
        "anonymous": [],
        "user_session": [("authorization", f"Bearer {alice}")],
        "user_session_cookie": [("cookie", f"dbbasic_session={alice}")],
        "api_key": [("authorization", f"Bearer {api_key}")],
        "device_token": [("authorization", f"Bearer {device}")],
        "wrong_admin_token": [("authorization", f"Token {'x' * 32}")],
        # an admin-role session is not the operator unless session admin
        # gates are on, exactly as for every other admin route
        "admin_role_session_gates_off": [("authorization", f"Bearer {root}")],
        "manager_role_session": [("authorization", f"Bearer {mia}")],
        "trusted_header_admin_role": [("x-dbbasic-user-id", "alice"), ("x-dbbasic-roles", "admin")],
    }


@pytest.mark.parametrize("subject", [{"user": "alice"}, {"subject": {"user_id": "alice"}},
                                     {"subject": {}}])
def test_every_non_admin_form_is_refused_even_asking_about_themselves(box, monkeypatch, subject):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    forms = _non_admin_forms(box, monkeypatch)
    for label, headers in forms.items():
        status, answer = why({**subject, "action": "read", "collection": "invoices", "id": "inv1"},
                             headers=headers)
        assert status in (401, 403), (label, status, answer)
        text = json.dumps(answer)
        assert "trace" not in text and "rule_id" not in text and "decided_by" not in text, label


def test_with_session_admin_gates_on_only_an_admin_role_session_gets_through(box, monkeypatch):
    """The same gate as /permissions/policy: with DBBASIC_ENABLE_SESSION_ADMIN_GATES a
    session holding one of the policy's admin roles is the operator; any other role is
    not, and there is no lesser 'policy reader' role."""
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    body = {"user": "alice", "action": "read", "collection": "invoices"}
    root = [("authorization", f"Bearer {_session(box, 'root')}")]
    for headers in (root, [("authorization", f"Bearer {_session(box, 'mia')}")],
                    [("authorization", f"Bearer {_session(box, 'alice')}")]):
        policy_status = request("/permissions/policy", headers=headers)[0]
        why_status, _ = why(body, headers=headers)
        assert why_status == policy_status, (headers, why_status, policy_status)
    assert why(body, headers=root)[0] == 200
    assert why(body, headers=[("authorization", f"Bearer {_session(box, 'mia')}")])[0] in (401, 403)


# --- it writes nothing and runs nothing ---------------------------------------------


def _snapshot(*roots):
    seen = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                path = Path(dirpath) / name
                stat = path.lstat()
                content = path.read_bytes() if path.is_file() else b""
                seen[str(path)] = (stat.st_mode, stat.st_size, stat.st_mtime_ns, content)
    return seen


def test_asking_writes_nothing_and_runs_no_hook(box, tmp_path):
    # Warm up first: a server's FIRST request of any kind writes
    # metrics/history.tsv (the server-wide metrics sample), whatever the
    # route; GET /permissions/policy does the same. That write is not this
    # route's, so the snapshot is taken after one call.
    why({"user": "alice", "action": "read", "collection": "invoices", "id": "inv1"})
    before = _snapshot(box, tmp_path / "objects")
    for body in (
        {"user": "alice", "action": "update", "collection": "invoices", "id": "inv1",
         "fields": ["status", "total"]},
        {"user": "alice", "action": "create", "collection": "invoices"},
        {"user": "bob", "action": "read", "collection": "invoices", "id": "inv2"},
        {"user": "alice", "action": "delete", "collection": "notes", "id": "n1"},
        {"subject": {"user_id": "alice"}, "action": "update", "collection": "invoices", "id": "inv1"},
    ):
        assert why(body)[0] == 200
    # a refused caller writes nothing either
    why({"user": "alice", "action": "read", "collection": "invoices"},
        headers=[("authorization", f"Bearer {'x' * 40}")])
    after = _snapshot(box, tmp_path / "objects")
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, changed
    assert not (tmp_path / "hook-ran").exists()


# --- a policy it cannot read --------------------------------------------------------


def _policy_file(data_dir):
    return data_dir / "permissions" / "policy.json"


@pytest.mark.parametrize("contents, detail", [
    ("{ broken", "invalid"),
    (json.dumps({**POLICY, "combining": "dron-1"}), "dron-1"),
])
def test_an_unreadable_policy_answers_503_with_detail_for_the_admin_only(box, contents, detail):
    _policy_file(box).write_text(contents)
    object_permission_store._POLICY_CACHE.clear()
    body = {"user": "alice", "action": "read", "collection": "invoices", "id": "inv1"}
    status, answer = why(body)
    assert status == 503, answer
    assert answer["code"] == "permission_policy_unavailable"
    assert detail in answer["error_detail"]
    assert "trace" not in answer
    alice = [("authorization", f"Bearer {_session(box, 'alice')}")]
    status, answer = why(body, headers=alice)
    assert status in (401, 403, 503) and "error_detail" not in answer


# --- the answer is the box's decision ------------------------------------------------

POOL = ["u1", "u2", "acme", "p1", "open", ""]
COLS = ["owner_id", "user_id", "account_id", "status", "n"]
VARIABLES = sorted(object_permissions.FILTER_VARIABLES)


def _random_rule(rng):
    effect = rng.choice(["allow", "allow", "deny", "require"])
    principal = rng.choice(["public", "registered", "owner", "role:a", "role:b", "user:u1",
                            "account:acme", "subscription:pro"]
                           + (["owner_fallback"] if effect == "deny" else []))
    row_filter = {}
    for column in rng.sample(COLS, rng.choice([0, 1, 1, 2] if effect != "require" else [1, 2])):
        if rng.random() < 0.5:
            row_filter[column] = rng.choice(POOL[:-1] + VARIABLES)
        else:
            row_filter[column] = {"op": rng.choice(["eq", "ne", "in"]),
                                  "value": rng.choice([rng.choice(POOL[:-1]), rng.sample(POOL[:-1], 2),
                                                       "$user_id"])}
    rule = {"effect": effect, "principal": principal,
            "actions": rng.sample(["read", "update", "delete", "create"], rng.randint(1, 3)),
            "collection": rng.choice(["notes", "notes", "tasks"])}
    if effect == "require" or row_filter:
        rule["row_filter"] = row_filter
    if effect == "allow" and rng.random() < 0.3:
        rule["fields"] = rng.sample(COLS, 2)
    if rng.random() < 0.1:
        rule["expires_at"] = (NOW - timedelta(days=1)).isoformat()
    return rule


def _random_subject(rng):
    return {
        "user_id": rng.choice([None, "u1", "u2"]),
        "account_id": rng.choice([None, "acme"]),
        "roles": rng.sample(["a", "b", "admin"], rng.choice([0, 0, 1, 2])),
        "subscriptions": rng.sample(["pro"], rng.choice([0, 1])),
    }


def test_the_answer_always_equals_check_permission_over_random_policies(box):
    """Property: for random policies, subjects, actions and rows, the route's
    decision is check_permission's on the same policy, subject and row."""
    rng = random.Random(20261206)
    rows = [{"id": f"r{i}", **{c: rng.choice(POOL) for c in COLS}} for i in range(6)]
    write_records(box, "notes", "\t".join(["id", *COLS]) + "\n"
                  + "".join("\t".join(r[k] for k in ["id", *COLS]) + "\n" for r in rows))
    path = _policy_file(box)
    cases = allowed = 0
    for round_ in range(60):
        payload = {"access_mode": rng.choice(["role_based", "role_based", "private", "registered"]),
                   "rules": [_random_rule(rng) for _ in range(rng.randint(0, 7))],
                   "user_roles": {"u2": ["a"]} if rng.random() < 0.3 else {}}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)
        object_permission_store._POLICY_CACHE.clear()
        policy = object_permission_store.load_policy(box)
        for _ in range(10):
            subject = _random_subject(rng)
            action = rng.choice(["read", "update", "delete", "create"])
            record_id = rng.choice([None, *[r["id"] for r in rows]])
            body = {"subject": subject, "action": action, "collection": "notes",
                    "now": NOW.isoformat()}
            if record_id is not None:
                body["id"] = record_id
            status, answer = why(body)
            assert status == 200, (payload, body, answer)
            record = (object_records.get_collection_record("notes", record_id, base_dir=box)
                      if record_id is not None else None)
            expected = object_permissions.check_permission(
                object_permissions.subject_from_dict(subject), action, policy=policy,
                collection="notes", record=record, now=NOW)
            assert answer["decision"] == object_permissions.decision_to_dict(expected), (payload, body)
            assert answer["trace"]["effect"] == ("allow" if expected.allowed else "deny")
            cases += 1
            allowed += expected.allowed
    assert cases == 600 and 0 < allowed < cases, (cases, allowed)


def test_explain_equals_check_permission_on_the_engine_grid():
    """The same property without HTTP, over many more cases: explain's
    decision is check_permission's for every random policy, including the
    dron-1 preview where field lists combine."""
    rng = random.Random(7)
    cases = 0
    for _ in range(300):
        rules = []
        for _ in range(rng.randint(0, 8)):
            raw = _random_rule(rng)
            rules.append(object_permissions.rule_from_dict(raw))
        policy = PermissionPolicy(access_mode=rng.choice(["role_based", "private", "registered"]),
                                  rules=tuple(rules))
        for _ in range(20):
            subject = object_permissions.subject_from_dict(_random_subject(rng))
            action = rng.choice(["read", "update", "delete", "create"])
            record = None if rng.random() < 0.3 else {"id": "r", **{c: rng.choice(POOL) for c in COLS}}
            answer = object_permission_why.explain(subject, action, policy=policy, collection="notes",
                                                   record=record, now=NOW, field_names=COLS)
            expected = object_permissions.check_permission(subject, action, policy=policy,
                                                           collection="notes", record=record, now=NOW)
            assert answer["decision"] == object_permissions.decision_to_dict(expected)
            for field in answer["fields"]:
                if action == "read" and expected.allowed:
                    assert (field["outcome"] == "shown") == object_permissions.rule_allows_field(
                        expected, field["name"])
            cases += 1
    assert cases == 6000
