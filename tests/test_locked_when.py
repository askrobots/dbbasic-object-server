"""Schema `locked_when`: a record in a settled state is frozen.

docs/logic-decisions.md #5 named this before it existed: "fields X are
locked when status = Y" was to live in each module's pre-write hook until
the third module wrote the same hook. Three did (hook_time_logs,
hook_expenses, hook_scans each carry an `_ALLOWED_AFTER_...` set), and a
review then found what every one of them shares:

  * the hook never ran on DELETE, so the frozen record could be removed;
  * the hook reads the record before the write lock, so an edit that
    arrives while the record is being approved is checked against the
    draft and lands on the approved row;
  * storage-level writers never reach the hook.

The declaration:

    "locked_when": [
      {"when": {"status": ["approved", "billed"]},
       "except": ["status", "invoice_id", "notes"]}
    ]

While the STORED record matches `when`, an update may change only the
`except` fields (and fields the server owns: computed and read-only), and
the record cannot be deleted unless the rule says `"allow_delete": true`.
It is checked by object_records inside the write lock, against the row as
it is at that moment, for every writer. Over HTTP a refusal is a 409 with
code "record_locked".
"""

import json
import threading

import pytest

import object_record_changes
import object_records
import object_schemas
import object_server
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request

AUTH = [("authorization", f"Token {TEST_ADMIN_TOKEN}")]

FIELDS = [
    {"name": "id"},
    {"name": "status", "type": "enum", "enum": ["draft", "approved", "billed"], "default": "draft"},
    {"name": "hours", "type": "integer"},
    {"name": "notes", "type": "text"},
    {"name": "invoice_id", "type": "text"},
    {"name": "owner_id", "type": "text"},
    {"name": "double_hours", "type": "computed", "formula": "hours * 2"},
    {"name": "stamped_at", "type": "text", "read_only": True},
    {"name": "tag", "type": "text", "store": "extra"},
]
FROZEN = [{"when": {"status": ["approved", "billed"]}, "except": ["status", "invoice_id", "notes"]}]


def stage(tmp_path, locked_when, *, storage=None, fields=FIELDS):
    data_dir = tmp_path / "data"
    schema = {"name": "entries", "version": 1, "fields": fields, "locked_when": locked_when}
    if storage:
        schema["storage"] = storage
    (data_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (data_dir / "schemas" / "entries.json").write_text(json.dumps(schema))
    return data_dir


def create(data_dir, record_id, **fields):
    return object_records.create_collection_record(
        "entries", {"id": record_id, **fields}, base_dir=data_dir, roots=[])


def update(data_dir, record_id, **changes):
    return object_records.update_collection_record(
        "entries", record_id, changes, base_dir=data_dir, roots=[])


def delete(data_dir, record_id):
    return object_records.delete_collection_record("entries", record_id, base_dir=data_dir, roots=[])


def get(data_dir, record_id):
    return object_records.get_collection_record("entries", record_id, base_dir=data_dir, roots=[])


@pytest.fixture(params=["classic", "append"])
def storage(request):
    return request.param


# --- the declaration ------------------------------------------------------------


def test_the_schema_keeps_a_lock_declaration_in_canonical_form():
    schema = object_schemas.normalize_schema("entries", {
        "name": "entries", "fields": FIELDS,
        "locked_when": [
            {"when": {"status": "approved"}},
            {"when": {"status": ["approved", "billed"], "owner_id": "ann"},
             "except": ["notes"], "allow_delete": True, "message": "Settled."},
        ]})
    assert schema["locked_when"] == [
        {"when": {"status": ["approved"]}, "except": [], "allow_delete": False},
        {"when": {"status": ["approved", "billed"], "owner_id": ["ann"]},
         "except": ["notes"], "allow_delete": True, "message": "Settled."},
    ]
    # A stored (already canonical) schema loads to the same thing.
    assert object_schemas.normalize_schema("entries", schema)["locked_when"] == schema["locked_when"]


@pytest.mark.parametrize("locked_when", [
    {"when": {"status": "approved"}},                       # not a list of rules
    ["approved"],
    [{}],                                                   # locked when... nothing?
    [{"when": {}}],                                         # an always-true rule is not a state
    [{"when": "approved"}],
    [{"when": {"status": []}}],
    [{"when": {"status": 7}}],
    [{"when": {"status": ["approved", 7]}}],
    [{"when": {"not a name": "x"}}],
    [{"when": {"status": "approved"}, "except": "notes"}],
    [{"when": {"status": "approved"}, "except": ["not a name"]}],
    [{"when": {"status": "approved"}, "allow_delete": "no"}],
    [{"when": {"status": "approved"}, "message": ""}],
    [{"when": {"status": "approved"}, "unless": ["notes"]}],  # a typo must not load as "lock nothing less"
], ids=lambda value: json.dumps(value))
def test_a_malformed_lock_declaration_is_refused_not_ignored(locked_when):
    with pytest.raises(ValueError):
        object_schemas.normalize_schema(
            "entries", {"name": "entries", "fields": FIELDS, "locked_when": locked_when})


# --- update ---------------------------------------------------------------------


def test_a_locked_record_refuses_a_change_to_a_frozen_field(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", hours="2", notes="first")

    with pytest.raises(object_records.RecordLockedError) as refusal:
        update(data_dir, "t1", hours="20", notes="and a note")

    error = refusal.value
    assert isinstance(error, ValueError)
    assert (error.collection, error.record_id, error.action) == ("entries", "t1", "update")
    assert error.fields == ["hours"]           # the frozen field, not the allowed one
    assert error.when == {"status": ["approved", "billed"]}
    assert "hours" in str(error) and "approved" in str(error)
    stored = get(data_dir, "t1")
    assert (stored["hours"], stored["notes"]) == ("2", "first")      # nothing landed, not even notes
    changes = object_record_changes.list_record_changes("entries", base_dir=data_dir)["changes"]
    assert [c["action"] for c in changes] == ["create"]


def test_a_locked_record_still_takes_changes_to_the_excepted_fields(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    assert update(data_dir, "t1", notes="queried by client")["notes"] == "queried by client"
    billed = update(data_dir, "t1", status="billed", invoice_id="inv-9")
    assert (billed["status"], billed["invoice_id"], billed["hours"]) == ("billed", "inv-9", "2")


def test_sending_a_frozen_field_back_unchanged_is_not_a_change(tmp_path, storage):
    """A form posts every field it shows. Refusing an unchanged value would
    make a locked record's notes uneditable from the generated form."""
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", hours="2", owner_id="ann")
    saved = update(data_dir, "t1", hours="2", owner_id="ann", status="approved", notes="ok")
    assert saved["notes"] == "ok"


def test_an_unlocked_record_is_unaffected_and_the_write_that_locks_it_is_free(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="draft", hours="2")
    assert update(data_dir, "t1", hours="3")["hours"] == "3"
    # The approving write itself may change anything: the STORED row is a draft.
    approved = update(data_dir, "t1", status="approved", hours="4")
    assert (approved["status"], approved["hours"]) == ("approved", "4")
    with pytest.raises(object_records.RecordLockedError):
        update(data_dir, "t1", hours="5")


def test_leaving_the_locked_state_and_editing_take_two_writes(tmp_path, storage):
    """One write that both unlocks and edits is judged against the stored,
    locked row -- otherwise `status` in `except` would be a skeleton key."""
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    with pytest.raises(object_records.RecordLockedError):
        update(data_dir, "t1", status="draft", hours="9")
    update(data_dir, "t1", status="draft")
    assert update(data_dir, "t1", hours="9")["hours"] == "9"


def test_fields_the_server_owns_are_never_frozen(tmp_path, storage):
    """A rollup or formula recomputed on a posted journal, a read-only stamp
    written by a trusted writer: neither is a person editing settled data,
    and a client cannot submit either."""
    data_dir = stage(tmp_path, [{"when": {"status": "approved"}, "except": ["status"]}],
                     storage=storage)
    create(data_dir, "t1", status="draft", hours="2")
    object_records.update_collection_record(
        "entries", "t1", {"status": "approved"}, base_dir=data_dir, roots=[])
    stamped = object_records.update_collection_record(
        "entries", "t1", {"stamped_at": "2026-07-01T00:00:00Z", "double_hours": "999"},
        base_dir=data_dir, roots=[], preserve_read_only=True, allow_computed_submission=True)
    assert stamped["stamped_at"] == "2026-07-01T00:00:00Z"


def test_a_field_stored_in_extra_is_frozen_like_any_other(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", tag="blue")
    with pytest.raises(object_records.RecordLockedError) as refusal:
        update(data_dir, "t1", tag="red")
    assert refusal.value.fields == ["tag"]
    assert get(data_dir, "t1")["tag"] == "blue"


def test_a_field_the_schema_does_not_declare_is_frozen_too(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    with pytest.raises(object_records.RecordLockedError) as refusal:
        update(data_dir, "t1", smuggled="value")
    assert refusal.value.fields == ["smuggled"]


def test_every_condition_of_a_rule_must_hold_and_every_matching_rule_applies(tmp_path):
    data_dir = stage(tmp_path, [
        {"when": {"status": "approved", "owner_id": "ann"}, "except": ["notes", "hours"]},
        {"when": {"status": ["approved", "billed"]}, "except": ["notes", "invoice_id"]},
    ])
    create(data_dir, "ann1", status="approved", owner_id="ann", hours="1")
    create(data_dir, "bob1", status="approved", owner_id="bob", hours="1")
    create(data_dir, "ann2", status="draft", owner_id="ann", hours="1")

    update(data_dir, "ann2", hours="2")                       # neither rule: a draft
    update(data_dir, "ann1", notes="both rules allow notes")
    with pytest.raises(object_records.RecordLockedError):     # rule 2 does not allow hours
        update(data_dir, "ann1", hours="2")
    with pytest.raises(object_records.RecordLockedError):     # rule 1 does not allow invoice_id
        update(data_dir, "ann1", invoice_id="inv-1")
    update(data_dir, "bob1", invoice_id="inv-1")              # only rule 2 matches bob's


def test_the_schemas_own_message_is_used_when_it_gives_one(tmp_path):
    data_dir = stage(tmp_path, [{"when": {"status": "approved"},
                                 "message": "Approved time is settled; add a correcting entry."}])
    create(data_dir, "t1", status="approved", hours="2")
    with pytest.raises(object_records.RecordLockedError) as refusal:
        update(data_dir, "t1", hours="3")
    assert str(refusal.value) == "Approved time is settled; add a correcting entry."


# --- delete ---------------------------------------------------------------------


def test_a_locked_record_cannot_be_deleted(tmp_path, storage):
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="billed", hours="2")
    create(data_dir, "t2", status="draft", hours="2")

    with pytest.raises(object_records.RecordLockedError) as refusal:
        delete(data_dir, "t1")

    assert (refusal.value.action, refusal.value.fields) == ("delete", [])
    assert "deleted" in str(refusal.value)
    assert get(data_dir, "t1")["status"] == "billed"
    assert delete(data_dir, "t2")["id"] == "t2"               # a draft goes as before
    changes = object_record_changes.list_record_changes("entries", base_dir=data_dir)["changes"]
    assert [(c["record_id"], c["action"]) for c in changes if c["action"] == "delete"] == [
        ("t2", "delete")]


def test_a_rule_may_freeze_fields_and_still_allow_deletion(tmp_path):
    data_dir = stage(tmp_path, [{"when": {"status": "approved"}, "allow_delete": True}])
    create(data_dir, "t1", status="approved", hours="2")
    with pytest.raises(object_records.RecordLockedError):
        update(data_dir, "t1", hours="3")
    assert delete(data_dir, "t1")["id"] == "t1"


def test_a_collection_without_the_key_is_untouched(tmp_path, storage):
    data_dir = stage(tmp_path, [], storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    assert update(data_dir, "t1", hours="3")["hours"] == "3"
    assert delete(data_dir, "t1")["id"] == "t1"


# --- the race a hook loses ---------------------------------------------------------


def test_an_edit_that_overlaps_the_approval_is_judged_against_the_approved_row(
        tmp_path, storage, monkeypatch):
    """The window: an editor's request has passed every pre-lock check
    (permissions, hook) against the DRAFT. Before it reaches the lock, the
    approval lands. A hook-based freeze lets the edit through -- it already
    decided. The lock check reads the row again under the lock."""
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    create(data_dir, "t1", status="draft", hours="2")
    real_lock = object_records._records_file_lock
    state = {"armed": True}

    def lock_after_the_approval(path):
        if state["armed"]:
            state["armed"] = False
            update(data_dir, "t1", status="approved")       # lands first
        return real_lock(path)

    monkeypatch.setattr(object_records, "_records_file_lock", lock_after_the_approval)

    with pytest.raises(object_records.RecordLockedError):
        update(data_dir, "t1", hours="200")                 # the editor's write

    stored = get(data_dir, "t1")
    assert (stored["status"], stored["hours"]) == ("approved", "2")


def test_threads_racing_an_approval_against_edits_never_edit_the_approved_row(tmp_path, storage):
    """Real overlap, no patching: one approver and many editors released
    together, many rounds. Whatever order they land in, no edit may be
    stored AFTER the approval -- so the hours the approval saw are the
    hours on file."""
    data_dir = stage(tmp_path, FROZEN, storage=storage)
    editors, rounds = 8, 12
    for round_number in range(rounds):
        record_id = f"t{round_number}"
        create(data_dir, record_id, status="draft", hours="1")
        barrier = threading.Barrier(editors + 1)
        crashed = []

        def approve(record_id=record_id, barrier=barrier):
            barrier.wait()
            update(data_dir, record_id, status="approved")

        def edit(n, record_id=record_id, barrier=barrier):
            barrier.wait()
            try:
                update(data_dir, record_id, hours=str(100 + n))
            except object_records.RecordLockedError:
                pass
            except Exception as exc:  # noqa: BLE001 - reported below
                crashed.append(repr(exc))

        threads = [threading.Thread(target=approve)]
        threads += [threading.Thread(target=edit, args=(n,)) for n in range(editors)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert crashed == []

        history = list(reversed(object_record_changes.list_record_changes(
            "entries", record_id=record_id, base_dir=data_dir)["changes"]))
        approved_at = next(i for i, change in enumerate(history)
                           if change["action"] == "update"
                           and change["after"]["status"] == "approved"
                           and change["before"]["status"] == "draft")
        assert history[approved_at + 1:] == [], (
            f"{record_id}: writes landed after the approval: "
            f"{[c['changed_fields'] for c in history[approved_at + 1:]]}")
        assert get(data_dir, record_id)["hours"] == history[approved_at]["after"]["hours"]


# --- over HTTP ---------------------------------------------------------------------


def http_site(tmp_path, monkeypatch, locked_when=FROZEN):
    data_dir = stage(tmp_path, locked_when)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    enable_admin_token(monkeypatch)
    return data_dir


def put(record_id, changes):
    return request(f"/collections/entries/records/{record_id}", method="PUT",
                   body=json.dumps(changes).encode("utf-8"), headers=AUTH)


def test_a_locked_update_over_http_is_a_409_that_names_the_frozen_fields(tmp_path, monkeypatch):
    data_dir = http_site(tmp_path, monkeypatch)
    create(data_dir, "t1", status="approved", hours="2")

    status, _, payload = put("t1", {"hours": "20", "notes": "x"})

    assert status == 409
    assert payload["status"] == "error"
    assert payload["code"] == "record_locked"
    assert payload["fields"] == ["hours"]
    assert "hours" in payload["error"]
    assert get(data_dir, "t1")["hours"] == "2"
    assert put("t1", {"notes": "x"})[0] == 200


def test_a_locked_delete_over_http_is_a_409_and_admin_is_not_exempt(tmp_path, monkeypatch):
    """The rule is about the record, not the caller. The admin token is the
    most trusted HTTP caller there is, and it is refused."""
    data_dir = http_site(tmp_path, monkeypatch)
    create(data_dir, "t1", status="billed", hours="2")

    status, _, payload = request(
        "/collections/entries/records/t1", method="DELETE", headers=AUTH)

    assert (status, payload["code"], payload["fields"]) == (409, "record_locked", [])
    assert get(data_dir, "t1")["status"] == "billed"


# --- the per-field form: `fields` freezes only what it names -------------------------

ONLY_HOURS = [{"when": {"status": ["approved"]}, "fields": ["hours", "invoice_id"]}]


def test_the_fields_form_is_kept_in_canonical_form_without_an_except_key():
    schema = object_schemas.normalize_schema("entries", {
        "name": "entries", "fields": FIELDS,
        "locked_when": [{"when": {"status": "approved"}, "fields": ["hours", "notes", "hours"],
                         "message": "Settled."}]})
    assert schema["locked_when"] == [
        {"when": {"status": ["approved"]}, "fields": ["hours", "notes"],
         "allow_delete": False, "message": "Settled."}]
    assert object_schemas.normalize_schema("entries", schema)["locked_when"] == schema["locked_when"]


@pytest.mark.parametrize("locked_when", [
    [{"when": {"status": "approved"}, "fields": ["hours"], "except": ["notes"]}],  # both: ambiguous
    [{"when": {"status": "approved"}, "fields": ["hours"], "except": []}],         # still both
    [{"when": {"status": "approved"}, "fields": []}],                              # freezes nothing
    [{"when": {"status": "approved"}, "fields": "hours"}],
    [{"when": {"status": "approved"}, "fields": ["not a name"]}],
    [{"when": {"status": "approved"}, "fields": ["hourz"]}],                       # a typo leaves the field editable
    [{"when": {"status": "approved"}, "fields": ["id"]}],
], ids=lambda value: json.dumps(value))
def test_a_malformed_fields_declaration_is_refused_not_ignored(locked_when):
    with pytest.raises(ValueError):
        object_schemas.normalize_schema(
            "entries", {"name": "entries", "fields": FIELDS, "locked_when": locked_when})


def test_with_fields_only_the_named_fields_are_frozen_and_new_ones_are_not(tmp_path, storage):
    data_dir = stage(tmp_path, ONLY_HOURS, storage=storage)
    create(data_dir, "t1", status="approved", hours="2", notes="a")
    # Not named: free, including a field nobody thought of when the rule was written.
    saved = update(data_dir, "t1", notes="b", owner_id="ann", status="billed")
    assert (saved["notes"], saved["owner_id"], saved["status"]) == ("b", "ann", "billed")
    # The rule is judged by the STORED row: billed no longer matches `approved`.
    assert update(data_dir, "t1", hours="9")["hours"] == "9"


def test_with_fields_a_named_field_is_refused_while_the_record_is_in_the_state(tmp_path, storage):
    data_dir = stage(tmp_path, ONLY_HOURS, storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    with pytest.raises(object_records.RecordLockedError) as refused:
        update(data_dir, "t1", hours="3", invoice_id="i1", notes="fine")
    assert refused.value.fields == ["hours", "invoice_id"]
    assert get(data_dir, "t1")["hours"] == "2"
    assert not get(data_dir, "t1").get("notes")
    # Sending a frozen field back unchanged is not a change.
    assert update(data_dir, "t1", hours="2", notes="ok")["notes"] == "ok"


def test_with_fields_the_record_still_cannot_be_deleted_unless_allowed(tmp_path, storage):
    data_dir = stage(tmp_path, ONLY_HOURS, storage=storage)
    create(data_dir, "t1", status="approved")
    with pytest.raises(object_records.RecordLockedError) as refused:
        delete(data_dir, "t1")
    assert refused.value.action == "delete"
    data_dir = stage(tmp_path / "again", [{**ONLY_HOURS[0], "allow_delete": True}], storage=storage)
    create(data_dir, "t1", status="approved")
    delete(data_dir, "t1")


def test_a_fields_rule_and_an_except_rule_compose_each_only_restricting(tmp_path, storage):
    data_dir = stage(tmp_path, [
        {"when": {"status": "approved"}, "fields": ["hours"]},
        {"when": {"status": "approved"}, "except": ["hours", "notes"]},
    ], storage=storage)
    create(data_dir, "t1", status="approved", hours="2")
    assert update(data_dir, "t1", notes="n")["notes"] == "n"
    for changes in ({"hours": "3"}, {"invoice_id": "i"}):
        with pytest.raises(object_records.RecordLockedError):
            update(data_dir, "t1", **changes)


def test_a_fields_refusal_over_http_is_the_same_409(tmp_path, monkeypatch):
    data_dir = http_site(tmp_path, monkeypatch, locked_when=ONLY_HOURS)
    create(data_dir, "t1", status="approved", hours="2")
    status, _, payload = put("t1", {"hours": "20", "notes": "x"})
    assert (status, payload["code"], payload["fields"]) == (409, "record_locked", ["hours"])
    assert put("t1", {"notes": "x"})[0] == 200


# --- retention ---------------------------------------------------------------------


def test_retention_refuses_a_collection_that_declares_settled_records(tmp_path):
    """prune_collection_records rewrites the file to the rows it keeps, so
    the delete check never ran: pointed at an append-mode collection it
    aged an approved entry out like a page view. Its only caller is the
    page_views retention pass, but the primitive took any collection. A
    collection that declares locked_when is not a log, and is refused."""
    data_dir = stage(tmp_path, FROZEN, storage="append",
                     fields=FIELDS + [{"name": "created_at", "type": "datetime", "read_only": True}])
    object_records.create_collection_record(
        "entries", {"id": "t1", "status": "approved", "hours": "2",
                    "created_at": "2020-01-01T00:00:00Z"},
        base_dir=data_dir, roots=[], preserve_read_only=True)

    with pytest.raises(ValueError, match="locked_when"):
        object_records.prune_collection_records(
            "entries", keep_newer_than="2026-01-01T00:00:00Z", base_dir=data_dir, roots=[])
    with pytest.raises(ValueError, match="locked_when"):
        object_records.prune_collection_records(
            "entries", keep_newer_than="2000-01-01T00:00:00Z", keep_last=0,
            base_dir=data_dir, roots=[])
    assert get(data_dir, "t1")["status"] == "approved"


def test_retention_still_ages_out_a_collection_without_locked_when(tmp_path):
    data_dir = stage(tmp_path, [], storage="append",
                     fields=FIELDS + [{"name": "created_at", "type": "datetime", "read_only": True}])
    object_records.create_collection_record(
        "entries", {"id": "t1", "status": "approved", "created_at": "2020-01-01T00:00:00Z"},
        base_dir=data_dir, roots=[], preserve_read_only=True)
    result = object_records.prune_collection_records(
        "entries", keep_newer_than="2026-01-01T00:00:00Z", base_dir=data_dir, roots=[])
    assert result["removed"] == 1
