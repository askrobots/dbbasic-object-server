"""object_access.Access answers what the record API answers, grants included.

The server resolves a subject's project grants (``project_access``,
``projects.owner_id``) and record shares (``record_shares``) before it asks
the permission engine; Access did not, so a project member or a sharee
the record API allows was refused by every object that asked Access, and
an object could not ask ``Access.relation_refusal`` without refusing them
too. The resolution now lives in object_access (``with_grants``) and the
server calls it, so there is one implementation.

The matrix asks both the same questions -- owner, project member (read and
write grants), sharee (read and write shares), stranger, admin role; read
and update; on a task in a project, a privately shared task and the
project itself -- and asserts the same answers:

- enforcement on: the record API's status (GET, and a PUT that changes
  nothing) against ``Access.can`` asked from inside an object the same
  caller runs, so Access sees the ``_identity`` the server really passes;
- enforcement off: unenforced, the record API answers a session with 401
  before it decides anything (only the admin token is served), so there
  is no HTTP answer to compare. The server's own subject resolution for
  the same credentials and the engine calls an enforced request makes are
  compared instead. Access is the policy's answer in every mode, which is
  why the holes in test_object_pointer_grants were open with enforcement
  off too. Access does not read the enforcement flag, so its answers in both
  modes are also asserted identical.
"""

from __future__ import annotations

import json

import pytest
from test_findings_access_control import _json, _text, make_site  # noqa: F401

import object_permission_store
import object_permissions
import object_server

PROBE = '''
import os
import object_access


def POST(request):
    access = object_access.Access(request.get("_identity"),
                                  base_dir=os.environ["DBBASIC_DATA_DIR"])
    answers = []
    for action, collection, record_id in request["questions"]:
        import object_records
        record = object_records.get_collection_record(
            collection, record_id, base_dir=os.environ["DBBASIC_DATA_DIR"])
        answers.append(access.can(action, collection, record))
    return {"answers": answers}
'''

USERS = {
    "alice": (),            # owns the project and both tasks
    "carol": (),            # project member, read
    "wendy": (),            # project member, write
    "dave": (),             # t-private shared with him, read
    "sam": (),              # t-private shared with him, write
    "bob": (),              # stranger
    "root": ("admin",),     # admin role
}
RECORDS = {
    ("tasks", "t-proj"): {"title": "In the project"},
    ("tasks", "t-private"): {"title": "Private"},
    ("tasks", "t-assigned"): {"title": "Assigned"},
    ("projects", "p1"): {"name": "P1"},
}
QUESTIONS = [(action, collection, record_id)
             for (collection, record_id) in RECORDS for action in ("read", "update")]


def _box(make_site, monkeypatch):
    site = make_site("app-tasks", "app-share")
    headers = {name: site.user(name, roles=list(roles)) for name, roles in USERS.items()}
    site.create("projects", {"id": "p1", "name": "P1", "owner_id": "alice"})
    site.create("tasks", {"id": "t-proj", "title": "In the project", "owner_id": "alice",
                          "project_id": "p1"})
    site.create("tasks", {"id": "t-private", "title": "Private", "owner_id": "alice"})
    site.create("tasks", {"id": "t-assigned", "title": "Assigned", "owner_id": "alice",
                          "assigned_to": "bob"})
    site.create("project_access", {"project_id": "p1", "user_id": "carol", "permission": "read"})
    site.create("project_access", {"project_id": "p1", "user_id": "wendy", "permission": "write"})
    for user, permission in (("dave", "read"), ("sam", "write")):
        site.create("record_shares", {"collection": "tasks", "record_id": "t-private",
                                      "user_id": user, "permission": permission,
                                      "granted_by": "alice"})
    (site.root / "action").mkdir(exist_ok=True)
    (site.root / "action" / "access_probe.py").write_text(PROBE)
    path = object_permission_store.policy_path(site.data)
    policy = json.loads(path.read_text())
    policy["rules"].append({"effect": "allow", "principal": "registered", "actions": ["execute"],
                            "object_id": "action_access_probe", "reason": "test probe"})
    path.write_text(json.dumps(policy))
    return site, headers


def _access_answers(site, headers):
    response = site.execute("action_access_probe", {"questions": QUESTIONS}, headers)
    assert response.status == 200, _text(response)
    return _json(response)["answers"]


def _api_call(site, headers, action, collection, record_id):
    path = f"/collections/{collection}/records/{record_id}"
    if action == "read":
        return site.call(path, headers=headers)
    return site.call(path, "PUT", RECORDS[(collection, record_id)], headers)


def _api_statuses(site, headers):
    return [_api_call(site, headers, *question).status for question in QUESTIONS]


def _server_answers(site, headers):
    """Enforcement off: the question the record API would enforce, asked of
    the server's own code -- the subject it resolves for these credentials
    (object_server._permission_subject, grants included) and the two engine
    calls an enforced GET or PUT makes (collection level, then the record).
    Unenforced, the HTTP answer to a session is a 401 before any decision is
    made (_admin_token_gate_error), so there is no HTTP answer to compare."""
    subject = object_server._permission_subject({name: value for name, value in headers})
    policy = object_permission_store.load_policy(site.data)
    answers = []
    for action, collection, record_id in QUESTIONS:
        assert _api_call(site, headers, action, collection, record_id).status == 401
        record = site.row(collection, record_id)
        answers.append(all(
            object_permissions.check_permission(subject, action, policy=policy,
                                                collection=collection, record=asked).allowed
            for asked in (None, record)))
    return answers


EXPECTED = {
    # (read, update) per record, in RECORDS order: t-proj, t-private, t-assigned, p1
    "alice": [True, True, True, True, True, True, True, True],
    "carol": [True, False, False, False, False, False, True, False],
    "wendy": [True, False, False, False, False, False, True, False],
    "dave": [False, False, True, False, False, False, False, False],
    "sam": [False, False, True, False, False, False, False, False],
    "bob": [False, False, False, False, True, True, False, False],
    "root": [True, True, True, True, True, True, True, True],
}


def test_access_and_the_record_api_agree_with_enforcement_on(make_site, monkeypatch):
    site, headers = _box(make_site, monkeypatch)
    for user, caller in headers.items():
        access = _access_answers(site, caller)
        api = [status == 200 for status in _api_statuses(site, caller)]
        assert access == api, (user, list(zip(QUESTIONS, access, api)))
        assert access == EXPECTED[user], (user, list(zip(QUESTIONS, access)))


def test_access_and_the_servers_decisions_agree_with_enforcement_off(make_site, monkeypatch):
    site, headers = _box(make_site, monkeypatch)
    enforced = {user: _access_answers(site, caller) for user, caller in headers.items()}
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    for user, caller in headers.items():
        access = _access_answers(site, caller)
        assert access == enforced[user], user        # Access does not read the flag
        server = _server_answers(site, caller)
        assert access == server, (user, list(zip(QUESTIONS, access, server)))


def test_a_grant_taken_away_is_gone_for_access_on_the_next_request(make_site, monkeypatch):
    """Fresh reads, as for the server: no grant outlives its row."""
    site, headers = _box(make_site, monkeypatch)
    assert _access_answers(site, headers["carol"])[0] is True
    import object_records
    grant = next(row for row in site.rows("project_access") if row["user_id"] == "carol")
    object_records.delete_collection_record("project_access", grant["id"], base_dir=site.data)
    assert _access_answers(site, headers["carol"])[0] is False
    assert site.call("/collections/tasks/records/t-proj", headers=headers["carol"]).status == 404
