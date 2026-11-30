"""The pre-write hook runs on DELETE too.

Before this, `hooks.before_write` gated create and update only: the delete
path ran permissions and nothing else, so a hook's rule that "approved time
is frozen" or "a posted journal is final" simply did not apply to removing
the record. A gate that can be walked round by deleting the evidence is not
a gate.

The contract a hook sees on delete (docs/validation-and-logic.md):

    {"collection": ..., "action": "delete",
     "record": <the row being deleted>, "existing": <the same row>,
     "changes": {}, "subject": {...}}

It may allow (None / {}) or refuse ({"error", "status"}). It may NOT
transform: there is no record to persist, so a hook that answers a delete
with {"record": ...} did not understand the question, and the delete is
refused (fail closed, like every other non-contract answer).

The second half of this file audits the hooks the packages ship. Every one
was written when only create and update reached it; none may start refusing
a delete by accident, crash on one, or answer one with a transform.
"""

import importlib.util
import json
import pathlib

import pytest

import object_execution
import object_record_changes
import object_records
import object_user_files
import python_object_runtime
from test_object_server import create_identity_session, request
from test_object_user_files import files_env, multipart_body
from test_pre_write_hooks import AUTH, create_gadget, list_gadgets, setup_env

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
RUNTIME = python_object_runtime.PythonObjectRuntime()


def delete_gadget(record_id, headers=AUTH):
    return request(f"/collections/gadgets/records/{record_id}", method="DELETE", headers=headers)


def recording_hook(path, then="return None"):
    """A hook that writes every request it is handed to `path` as JSON lines."""
    return (
        "import json\n"
        "def BEFORE_WRITE(request):\n"
        f"    with open({str(path)!r}, 'a') as handle:\n"
        "        handle.write(json.dumps(request, sort_keys=True) + '\\n')\n"
        f"    {then}\n"
    )


def recorded(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- the platform contract ----------------------------------------------------


def test_delete_runs_the_hook_with_the_action_and_the_row_being_deleted(tmp_path, monkeypatch):
    log = tmp_path / "hook-requests"
    setup_env(tmp_path, monkeypatch, hook_source=recording_hook(log))
    status, _, _ = create_gadget({"id": "g1", "name": "widget", "qty": "5"})
    assert status in (200, 201)

    status, _, payload = delete_gadget("g1")

    assert status == 200 and payload["deleted"] is True
    assert list_gadgets() == []
    seen = recorded(log)
    assert [entry["action"] for entry in seen] == ["create", "delete"]
    on_delete = seen[1]
    assert on_delete["collection"] == "gadgets"
    assert on_delete["existing"]["id"] == "g1"
    assert on_delete["existing"]["name"] == "widget"
    assert on_delete["existing"]["qty"] == "5"
    # `record` is the row being acted on, which for a delete is the row that
    # is about to go: a hook reading request["record"] reads real values.
    assert on_delete["record"] == on_delete["existing"]
    assert on_delete["changes"] == {}
    assert set(on_delete["subject"]) == {"user_id", "roles"}


def test_a_hook_can_refuse_a_delete_with_its_own_message_and_status(tmp_path, monkeypatch):
    setup_env(
        tmp_path,
        monkeypatch,
        hook_source=(
            "def BEFORE_WRITE(request):\n"
            "    if request['action'] == 'delete' and int(request['existing'].get('qty') or 0) > 0:\n"
            "        return {'error': 'Stocked gadgets cannot be deleted', 'status': 409}\n"
            "    return None\n"
        ),
    )
    assert create_gadget({"id": "g1", "name": "widget", "qty": "5"})[0] in (200, 201)
    assert create_gadget({"id": "g2", "name": "spare", "qty": "0"})[0] in (200, 201)

    status, _, payload = delete_gadget("g1")
    assert status == 409
    assert payload["code"] == "hook_rejected"
    assert payload["error"] == "Stocked gadgets cannot be deleted"
    assert [row["id"] for row in list_gadgets()] == ["g1", "g2"]

    # The same hook lets the unstocked one go.
    status, _, _ = delete_gadget("g2")
    assert status == 200
    assert [row["id"] for row in list_gadgets()] == ["g1"]


def test_a_refused_delete_writes_no_change_log_entry(tmp_path, monkeypatch):
    data_dir = setup_env(
        tmp_path,
        monkeypatch,
        hook_source=(
            "def BEFORE_WRITE(request):\n"
            "    if request['action'] == 'delete':\n"
            "        return {'error': 'no', 'status': 409}\n"
        ),
    )
    assert create_gadget({"id": "g1", "name": "widget"})[0] in (200, 201)
    assert delete_gadget("g1")[0] == 409
    changes = object_record_changes.list_record_changes("gadgets", base_dir=data_dir)["changes"]
    assert [change["action"] for change in changes] == ["create"]


@pytest.mark.parametrize(
    "hook_source",
    [
        None,  # declared, but the object does not exist
        "def BEFORE_WRITE(request):\n    if request['action'] == 'delete':\n        raise RuntimeError('boom')\n",
        "def BEFORE_WRITE(request):\n    if request['action'] == 'delete':\n        return 'nope'\n",
    ],
    ids=["missing", "raising", "non-contract"],
)
def test_a_broken_hook_fails_closed_on_delete(tmp_path, monkeypatch, hook_source):
    data_dir = setup_env(tmp_path, monkeypatch, hook_source=hook_source)
    object_records.create_collection_record(
        "gadgets", {"id": "g1", "name": "widget"}, base_dir=data_dir)

    status, _, payload = delete_gadget("g1")

    assert status == 500
    assert payload["code"] == "hook_failed"
    assert [row["id"] for row in list_gadgets()] == ["g1"]


def test_a_transform_is_not_an_answer_to_a_delete(tmp_path, monkeypatch):
    """A hook written for create/update that stamps the record and returns
    it has not decided anything about the delete it was asked about. Letting
    the delete through would be a gate passing on a misunderstanding."""
    data_dir = setup_env(
        tmp_path,
        monkeypatch,
        hook_source=(
            "def BEFORE_WRITE(request):\n"
            "    record = dict(request['record'])\n"
            "    record['name'] = record.get('name', '').upper()\n"
            "    return {'record': record}\n"
        ),
    )
    object_records.create_collection_record(
        "gadgets", {"id": "g1", "name": "widget"}, base_dir=data_dir)

    status, _, payload = delete_gadget("g1")

    assert status == 500
    assert payload["code"] == "hook_failed"
    assert [row["name"] for row in list_gadgets()] == ["widget"]


def test_a_denied_delete_never_reaches_the_hook(tmp_path, monkeypatch):
    log = tmp_path / "hook-requests"
    data_dir = setup_env(tmp_path, monkeypatch, hook_source=recording_hook(log))
    object_records.create_collection_record(
        "gadgets", {"id": "g1", "name": "widget"}, base_dir=data_dir)

    status, _, _ = delete_gadget("g1", headers=[])  # no admin token

    assert status in (401, 403)
    assert not log.exists()
    assert [row["id"] for row in list_gadgets()] == ["g1"]


def test_deleting_a_missing_record_never_reaches_the_hook(tmp_path, monkeypatch):
    log = tmp_path / "hook-requests"
    setup_env(tmp_path, monkeypatch, hook_source=recording_hook(log))
    assert delete_gadget("nope")[0] == 404
    assert not log.exists()


def test_trusted_server_side_deletes_bypass_hooks(tmp_path, monkeypatch):
    log = tmp_path / "hook-requests"
    data_dir = setup_env(
        tmp_path, monkeypatch,
        hook_source=recording_hook(log, then="return {'error': 'would refuse', 'status': 409}"))
    object_records.create_collection_record(
        "gadgets", {"id": "g1", "name": "widget"}, base_dir=data_dir)

    removed = object_records.delete_collection_record("gadgets", "g1", base_dir=data_dir)

    assert removed["id"] == "g1"
    assert not log.exists()


def test_a_collection_without_a_hook_deletes_unchanged(tmp_path, monkeypatch):
    setup_env(tmp_path, monkeypatch, declare_hook=False)
    assert create_gadget({"id": "g1", "name": "widget"})[0] in (200, 201)
    status, _, payload = delete_gadget("g1")
    assert status == 200 and payload["deleted"] is True
    assert list_gadgets() == []


def test_an_update_hook_sees_the_previous_record_beside_the_new_one(tmp_path, monkeypatch):
    """`existing` is the stored row before the write, `record` the row as it
    would be after, `changes` only what the caller sent -- so a hook can
    freeze a field by comparing the two."""
    log = tmp_path / "hook-requests"
    setup_env(tmp_path, monkeypatch, hook_source=recording_hook(log))
    assert create_gadget({"id": "g1", "name": "widget", "qty": "5"})[0] in (200, 201)

    status, _, _ = request(
        "/collections/gadgets/records/g1", method="PUT",
        body=json.dumps({"qty": "9"}).encode("utf-8"), headers=AUTH)

    assert status == 200
    on_update = recorded(log)[1]
    assert on_update["action"] == "update"
    assert (on_update["existing"]["qty"], on_update["existing"]["name"]) == ("5", "widget")
    assert (on_update["record"]["qty"], on_update["record"]["name"]) == ("9", "widget")
    assert on_update["changes"] == {"qty": "9"}


# --- the other way a record is deleted: a stored file --------------------------


def files_with_hook(tmp_path, monkeypatch, hook_source):
    data_dir = files_env(tmp_path, monkeypatch)
    schema_file = data_dir / "schemas" / "files.json"
    schema = json.loads(schema_file.read_text())
    schema["hooks"] = {"before_write": "hook_files"}
    schema_file.write_text(json.dumps(schema))
    hook_dir = tmp_path / "objects" / "hook"
    hook_dir.mkdir(parents=True)
    (hook_dir / "files.py").write_text(hook_source)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    return data_dir


def test_deleting_a_file_runs_the_files_hook_and_a_refusal_keeps_the_bytes(tmp_path, monkeypatch):
    """/api/files and WebDAV delete a `files` record through their own
    helper, not the collection route. A hook on `files` gates creates there
    already; a delete that skipped it would be a second door."""
    data_dir = files_with_hook(
        tmp_path, monkeypatch,
        "def BEFORE_WRITE(request):\n"
        "    if request['action'] == 'delete' and request['existing'].get('description') == 'keep':\n"
        "        return {'error': 'This file is on legal hold', 'status': 409}\n"
        "    return None\n")
    token, _ = create_identity_session({"user_id": "dan"})
    bearer = [("authorization", f"Bearer {token}")]
    ids = {}
    for name, description in (("held.txt", "keep"), ("loose.txt", "")):
        body, content_type = multipart_body(
            "file", name, b"file bytes here", extra=[("description", description)])
        status, _, uploaded = request(
            "/api/files", method="POST", body=body,
            headers=bearer + [("content-type", content_type)])
        assert status == 201, uploaded
        ids[name] = uploaded["file"]["id"]

    status, _, payload = request(f"/api/files/{ids['held.txt']}", method="DELETE", headers=bearer)
    assert status == 409
    assert payload["code"] == "hook_rejected"
    assert object_user_files.read_file("dan", ids["held.txt"], base_dir=data_dir) == b"file bytes here"
    assert object_records.get_collection_record("files", ids["held.txt"], base_dir=data_dir)

    status, _, payload = request(f"/api/files/{ids['loose.txt']}", method="DELETE", headers=bearer)
    assert status == 200 and payload["deleted"] is True
    with pytest.raises(object_user_files.UserFileNotFoundError):
        object_user_files.read_file("dan", ids["loose.txt"], base_dir=data_dir)


# --- the shipped hooks, asked about a delete -----------------------------------
#
# Every hook under packages/*/objects/hook/ predates this. Each is asked
# about deleting rows in every state its own gates care about, by the owner
# and by somebody else, with no data directory to read from. The lasting
# invariant is NOT "always allows" -- a later change may teach a hook to
# refuse deleting settled evidence, or any row of an append-only ledger, and
# should -- but that a hook never answers a delete with a crash, a
# transform, or a refusal that was written about something else.

HOOKS = sorted(PACKAGES.glob("*/objects/hook/*.py"))

STATES = ("", "draft", "open", "submitted", "approved", "billed", "posted", "confirmed",
          "resolved", "received", "shipped", "matched", "bounced")


def load_hook(path):
    spec = importlib.util.spec_from_file_location(f"audit_hook_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def schema_for_hook(path):
    """The schema that wires this hook: hook/<name>.py is hook_<name>."""
    hook_id = f"hook_{path.stem}"
    for schema_path in (path.parents[2] / "schemas").glob("*.json"):
        schema = json.loads(schema_path.read_text())
        if (schema.get("hooks") or {}).get("before_write") == hook_id:
            return schema
    raise AssertionError(f"no schema in {path.parents[2].name} declares {hook_id}")


def plausible_row(schema, status, owner):
    row = {}
    for field in schema["fields"]:
        name, kind = field["name"], str(field.get("type") or "text").lower()
        if kind in ("integer", "int", "number", "float", "currency"):
            row[name] = "0"
        elif kind in ("boolean", "bool"):
            row[name] = "true"
        elif kind in ("date",):
            row[name] = "2026-07-01"
        elif kind in ("datetime", "timestamp"):
            row[name] = "2026-07-01T09:00:00Z"
        else:
            row[name] = f"some-{name}"
    row.update({"id": "r1", "owner_id": owner})
    if "status" in row:
        row["status"] = status
    return row


def test_there_are_hooks_to_audit():
    # 17 until wallets, scans and app_settings became declarations (unique,
    # locked_when) and their hooks were deleted; 13 after usage_events'
    # "quantity above zero" became validation.exclusive_min.
    assert len(HOOKS) >= 13, [path.name for path in HOOKS]


@pytest.mark.parametrize("path", HOOKS, ids=lambda path: f"{path.parents[2].name}/{path.stem}")
def test_no_shipped_hook_crashes_on_transforms_or_wrongly_refuses_a_delete(path, tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "nothing-installed"))
    schema = schema_for_hook(path)
    hook = load_hook(path)

    for status in STATES:
        for owner, actor in (("ann", "ann"), ("ann", "bob")):
            row = plausible_row(schema, status, owner)
            request_payload = {
                "collection": schema["name"], "action": "delete",
                "record": dict(row), "existing": dict(row), "changes": {},
                "subject": {"user_id": actor, "roles": ["manager"]},
            }
            answer = hook.BEFORE_WRITE(request_payload)  # must not raise
            where = f"{path.stem}: delete of a {status or 'blank-status'} row by {actor}"
            if answer in (None, {}):
                continue
            assert isinstance(answer, dict), f"{where} answered {answer!r}"
            assert answer.get("record") is None, f"{where} answered with a transform"
            # A refusal is allowed only as a deliberate delete gate: it must
            # be a 409 ("this is settled", or "this ledger is append-only"
            # for a collection where no row may ever go) or a 503 (the gate
            # could not read what it needs, and nothing is installed here),
            # never the 400/403 of a create or update rule misfiring on a
            # row that is merely being removed.
            assert answer.get("error") and answer.get("status") in (409, 503), (
                f"{where} answered {answer!r}")


def test_deleting_an_approved_time_log_is_not_mistaken_for_approving_it(tmp_path, monkeypatch):
    """hook_time_logs decides "is this being approved?" from the status the
    record would have. Asked about a delete with no guard, it saw an
    approved row with no approved `existing` and ran the APPROVAL gate: the
    owner was refused with "nobody approves their own hours" (403) and
    anybody else got a rate-stamping transform back. Neither is a decision
    about a delete."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "nothing-installed"))
    hook = load_hook(PACKAGES / "app-timers" / "objects" / "hook" / "time_logs.py")
    row = {"id": "t1", "status": "approved", "billable": "true", "owner_id": "ann",
           "ended_at": "2026-07-01T11:00:00Z", "duration_seconds": "7200",
           "amount_cents": "24000", "approved_by": "bob"}
    for actor in ("ann", "bob"):
        answer = hook.BEFORE_WRITE({
            "collection": "time_logs", "action": "delete", "record": dict(row),
            "existing": dict(row), "changes": {},
            "subject": {"user_id": actor, "roles": []}})
        assert answer is None or answer.get("status") == 409, answer


def test_deleting_an_approved_expense_is_not_mistaken_for_approving_it(tmp_path, monkeypatch):
    """The same misfire in hook_expenses, which shares the shape."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "nothing-installed"))
    hook = load_hook(PACKAGES / "app-finance" / "objects" / "hook" / "expenses.py")
    row = {"id": "e1", "status": "approved", "billable": "true", "owner_id": "ann",
           "amount_cents": "5000", "incurred_on": "2026-07-01", "approved_by": "bob"}
    for actor in ("ann", "bob"):
        answer = hook.BEFORE_WRITE({
            "collection": "expenses", "action": "delete", "record": dict(row),
            "existing": dict(row), "changes": {},
            "subject": {"user_id": actor, "roles": []}})
        assert answer is None or answer.get("status") == 409, answer


def test_the_time_log_hook_through_the_real_object_runtime_allows_a_draft_delete(tmp_path, monkeypatch):
    """One hook driven the way the server drives it (execute_object), so the
    audit above is not only a statement about importing the module."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "nothing-installed"))
    row = {"id": "t1", "status": "draft", "owner_id": "ann"}
    result = object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "hook_time_logs", method="BEFORE_WRITE",
            payload={"collection": "time_logs", "action": "delete", "record": row,
                     "existing": row, "changes": {},
                     "subject": {"user_id": "ann", "roles": []}}),
        roots=[PACKAGES / "app-timers" / "objects"])
    assert result.ok and result.result is None
