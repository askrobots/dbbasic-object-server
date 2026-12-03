"""A chat attachment is read only when GET /api/files/{id} would serve it.

Attaching a file sends its contents to an AI provider, so it is a read of the
file. The chat route checked only that the caller owned the record, so under
an enforced policy that grants nothing on files the owner fallback alone let
the bytes out, while /api/files and WebDAV refused the same owner the same
file. It now asks the same question as GET /api/files: the collection-level
read first (no record, so no owner fallback), then the file itself. A refusal
is a 400 like any other bad attachment, made before the provider is called.

With enforcement off or in audit mode nothing changes: an owner attaches
their own file, and nobody attaches anyone else's. In audit mode the same
questions are asked and recorded in the permission audit log, would-be
refusals included.
"""

from __future__ import annotations

import json

import pytest
from ai_fakes import anthropic_message, chat_server, install_fake_transport, text_block
from test_object_server import raw_request, save_permission_policy, write_records

import object_permission_audit
import object_server
import object_user_files

OWNER, OTHER, ADMIN = "dan", "eve", "boss"
USER_ROLES = {ADMIN: ["admin"]}

POLICIES = {
    "no_rules": {"access_mode": "role_based", "rules": [], "user_roles": USER_ROLES},
    "allow_read": {
        "access_mode": "role_based",
        "user_roles": USER_ROLES,
        "rules": [
            {
                "effect": "allow",
                "principal": "registered",
                "actions": ["read"],
                "collection": "files",
                "row_filter": {"owner_id": "$user_id"},
                "reason": "own files, read only",
            }
        ],
    },
    # passes the collection-level question (an allow rule matches there) but
    # refuses the owner's private file itself: only public files, and the
    # owner fallback switched off for reads
    "public_only": {
        "access_mode": "role_based",
        "user_roles": USER_ROLES,
        "rules": [
            {
                "effect": "allow",
                "principal": "registered",
                "actions": ["read"],
                "collection": "files",
                "row_filter": {"is_public": "true"},
                "reason": "public files only",
            },
            {
                "effect": "deny",
                "principal": "owner_fallback",
                "actions": ["read"],
                "collection": "files",
                "reason": "only what the rules say",
            },
        ],
    },
}
MODES = ("enforced", "audit", "off")
# subject -> (the caller, whose file they attach)
SUBJECTS = {
    "owner": (OWNER, OWNER),
    "other": (OTHER, OWNER),
    "admin": (ADMIN, ADMIN),  # an admin role attaching their own file
    "admin_others": (ADMIN, OWNER),  # ...and someone else's: still owner-only
}


def _set_mode(monkeypatch, mode):
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV, raising=False)
    monkeypatch.delenv(object_server.PERMISSION_AUDIT_ENV, raising=False)
    if mode == "enforced":
        monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
        monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    elif mode == "audit":
        monkeypatch.setenv(object_server.PERMISSION_AUDIT_ENV, "true")


def _box(tmp_path, monkeypatch, mode, policy, caller, file_owner):
    """A box with one text file of file_owner's, and a signed-in caller who
    has a stored provider key. The mode is set last, so the setup requests
    are not themselves decided by the policy."""
    data_dir, headers = chat_server(tmp_path, monkeypatch, user=caller)
    write_records(
        data_dir, "files",
        f"id\tfilename\tcontent_type\tsize\tis_public\towner_id\n"
        f"f1\tnotes.txt\ttext/plain\t6\tfalse\t{file_owner}\n",
    )
    object_user_files.save_file(file_owner, "f1", b"secret", base_dir=data_dir)
    monkeypatch.setenv(object_server.USER_FILES_ENABLED_ENV, "true")
    save_permission_policy(data_dir, POLICIES[policy])
    _set_mode(monkeypatch, mode)
    return data_dir, headers


def _attach(monkeypatch, headers, attachments, *, stream=False):
    calls = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("read it")])], seen=calls)
    body = {"message": "summarize", "attachments": attachments}
    if stream:
        body["stream"] = True
    status, _, payload = raw_request(
        "/api/ai/chat", method="POST", body=json.dumps(body).encode(), headers=headers,
    )
    return status, payload, calls


def _expected(mode, policy, subject):
    """ok; hidden (answered like a missing file); or refused at the
    collection level (the same answer for every id)."""
    caller, file_owner = SUBJECTS[subject]
    admin = caller == ADMIN
    if mode == "enforced" and policy == "no_rules" and not admin:
        return "refused"  # no rule grants read on files; the owner fallback does not answer that
    if caller != file_owner:
        return "hidden"  # owner-only, in every mode, admin role or not
    if mode != "enforced" or admin or policy == "allow_read":
        return "ok"
    return "hidden"  # public_only: the collection passes, the private file does not


@pytest.mark.parametrize("subject", sorted(SUBJECTS))
@pytest.mark.parametrize("policy", sorted(POLICIES))
@pytest.mark.parametrize("mode", MODES)
def test_an_attachment_is_read_only_when_the_policy_allows_it(tmp_path, monkeypatch, mode, policy, subject):
    caller, file_owner = SUBJECTS[subject]
    _, headers = _box(tmp_path, monkeypatch, mode, policy, caller, file_owner)

    status, raw, calls = _attach(monkeypatch, headers, ["f1"])
    payload = json.loads(raw)

    if _expected(mode, policy, subject) == "ok":
        assert status == 200, payload
        assert len(calls) == 1
        assert "secret" in json.dumps(calls[0]["body"])
        return
    assert status == 400, payload
    assert calls == [], "the provider was called for a refused attachment"
    assert "notes.txt" not in raw.decode()
    assert "secret" not in raw.decode()
    [problem] = payload["problems"]
    if _expected(mode, policy, subject) == "hidden":
        assert problem.startswith("f1: no such file among yours")
    else:
        assert "f1" not in problem and "permission policy does not let you read files" in problem


@pytest.mark.parametrize("subject", sorted(SUBJECTS))
@pytest.mark.parametrize("policy", sorted(POLICIES))
def test_chat_and_the_file_route_agree_under_enforcement(tmp_path, monkeypatch, policy, subject):
    caller, file_owner = SUBJECTS[subject]
    _, headers = _box(tmp_path, monkeypatch, "enforced", policy, caller, file_owner)

    file_status = raw_request("/api/files/f1", headers=headers[:1])[0]
    chat_status, raw, calls = _attach(monkeypatch, headers, ["f1"])

    assert (chat_status == 200) == bool(calls)
    if subject == "admin_others":
        # the file route serves an admin role anyone's file; chat attachments
        # stay owner-only, so chat never does more than the file route
        assert (file_status, chat_status) == (200, 400), raw
        return
    assert (file_status == 200) == (chat_status == 200), (file_status, raw)


def test_a_refused_file_is_indistinguishable_from_a_missing_one(tmp_path, monkeypatch):
    """A file refused on the record gives the same problem text as an id
    that does not exist."""
    _, headers = _box(tmp_path, monkeypatch, "enforced", "public_only", OWNER, OWNER)
    status, raw, calls = _attach(monkeypatch, headers, ["f1", "nosuch"])
    payload = json.loads(raw)
    assert status == 400 and calls == []
    refused, missing = payload["problems"]
    assert refused.replace("f1", "ID") == missing.replace("nosuch", "ID")


def test_a_collection_refusal_is_one_problem_whatever_the_ids(tmp_path, monkeypatch):
    """Refused at the collection level, the answer does not depend on which
    ids were sent, so it says nothing about which exist."""
    _, headers = _box(tmp_path, monkeypatch, "enforced", "no_rules", OWNER, OWNER)
    answers = []
    for ids in (["f1"], ["nosuch"], ["f1", "nosuch"]):
        status, raw, calls = _attach(monkeypatch, headers, ids)
        assert status == 400 and calls == []
        answers.append(json.loads(raw))
    assert answers[0] == answers[1] == answers[2]


def test_one_refused_attachment_sends_none_of_them(tmp_path, monkeypatch):
    """No partial send: an allowed file next to a refused one is not sent."""
    data_dir, headers = _box(tmp_path, monkeypatch, "enforced", "allow_read", OWNER, OWNER)
    write_records(
        data_dir, "files",
        "id\tfilename\tcontent_type\tsize\tis_public\towner_id\n"
        "f1\tnotes.txt\ttext/plain\t6\tfalse\tdan\n"
        "f2\ttheirs.txt\ttext/plain\t6\tfalse\teve\n",
    )
    object_user_files.save_file(OTHER, "f2", b"theirs", base_dir=data_dir)
    status, raw, calls = _attach(monkeypatch, headers, ["f1", "f2"])
    assert status == 400 and calls == [], raw


def test_a_refused_attachment_on_a_streamed_turn_is_refused_before_the_stream(tmp_path, monkeypatch):
    _, headers = _box(tmp_path, monkeypatch, "enforced", "no_rules", OWNER, OWNER)
    status, raw, calls = _attach(monkeypatch, headers, ["f1"], stream=True)
    assert status == 400 and calls == [], raw


def test_without_attachments_chat_is_unchanged_under_a_policy_with_no_files_rules(tmp_path, monkeypatch):
    """The files question is asked only when something is attached."""
    _, headers = _box(tmp_path, monkeypatch, "enforced", "no_rules", OWNER, OWNER)
    status, raw, calls = _attach(monkeypatch, headers, [])
    assert status == 200 and len(calls) == 1, raw


def test_an_unreadable_policy_is_a_503_not_a_missing_file(tmp_path, monkeypatch):
    """Under enforcement an unreadable policy decides nothing: the chat says
    so as the file route does (503), sends nothing, and does not blame the
    attachment."""
    import object_permission_store

    data_dir, headers = _box(tmp_path, monkeypatch, "enforced", "allow_read", OWNER, OWNER)
    object_permission_store.policy_path(data_dir).write_text("{not json")
    file_status = raw_request("/api/files/f1", headers=headers[:1])[0]
    status, raw, calls = _attach(monkeypatch, headers, ["f1"])
    assert (status, file_status) == (503, 503), raw
    assert calls == []
    assert json.loads(raw)["code"] == object_server.PERMISSION_POLICY_UNAVAILABLE_CODE


@pytest.mark.parametrize("policy", sorted(POLICIES))
def test_audit_mode_records_the_attachment_decisions(tmp_path, monkeypatch, policy):
    """Audit mode serves the attachment as off does, but records what
    enforcement would have decided, a would-be refusal included: the
    attachment path returned before asking, so it left no audit entry."""
    data_dir, headers = _box(tmp_path, monkeypatch, "audit", policy, OWNER, OWNER)
    before = object_permission_audit.get_permission_audit(data_dir, collection="files")

    status, raw, calls = _attach(monkeypatch, headers, ["f1"])
    assert status == 200 and len(calls) == 1, raw

    entries = object_permission_audit.get_permission_audit(data_dir, collection="files")
    entries = entries[len(before):]
    assert [(e["action"], e["enforced"], e["subject"]["user_id"]) for e in entries] == [
        ("read", False, OWNER), ("read", False, OWNER)]   # the collection, then the file
    would_be = "refused" if _expected("enforced", policy, "owner") != "ok" else "ok"
    allowed = [e["decision"]["allowed"] for e in entries]
    assert all(allowed) == (would_be == "ok"), entries


def test_off_mode_records_nothing(tmp_path, monkeypatch):
    data_dir, headers = _box(tmp_path, monkeypatch, "off", "no_rules", OWNER, OWNER)
    status, raw, _ = _attach(monkeypatch, headers, ["f1"])
    assert status == 200, raw
    assert object_permission_audit.get_permission_audit(data_dir, collection="files") == []
