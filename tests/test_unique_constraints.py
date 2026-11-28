"""Schema `unique` constraints: enforced inside the write lock.

Why this exists. A duplicate check in a pre-write hook reads the
collection, finds nothing, and lets the write through -- but the hook runs
BEFORE the write lock, so two overlapping requests both read "nothing" and
both land (AGENTS.md: "hooks cannot close a race"). Storage-level writers
(the daemon, handlers) never reach a hook at all. One usage event was
billed twice, one wallet top-up credited twice, one bank line stored twice,
one setting key configured twice, all by this window.

A constraint declared in the schema is checked by object_records under the
same lock that performs the append, for EVERY writer:

    "unique": [
      {"fields": ["event_id"], "scope": ["owner_id"]},
      {"fields": ["code"], "ignore_case": true}
    ]

- `fields` is the key. A row whose key has a blank part is exempt: most
  wallets have no code, and that is not a collision.
- `scope` narrows it ("unique per owner"). A blank scope is an ordinary
  value: two ownerless rows with the same key DO collide.
- Values are compared trimmed; `ignore_case` also folds case.
- A violation raises object_records.UniqueConstraintError; over HTTP it is
  a 409 with code "unique_violation".
"""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import object_record_changes
import object_records
import object_schemas
import object_server
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request

REPO_ROOT = str(Path(__file__).resolve().parents[1])
AUTH = [("authorization", f"Token {TEST_ADMIN_TOKEN}")]

FIELDS = [
    {"name": "id"},
    {"name": "owner_id", "type": "text"},
    {"name": "event_id", "type": "text"},
    {"name": "code", "type": "text"},
    {"name": "quantity", "type": "integer"},
]
PER_OWNER = [{"fields": ["event_id"], "scope": ["owner_id"]}]


def stage(tmp_path, unique, *, storage=None, collection="events", fields=FIELDS):
    data_dir = tmp_path / "data"
    schema = {"name": collection, "version": 1, "fields": fields, "unique": unique}
    if storage:
        schema["storage"] = storage
    schema_dir = data_dir / "schemas"
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / f"{collection}.json").write_text(json.dumps(schema))
    return data_dir


def create(data_dir, record_id, collection="events", **fields):
    return object_records.create_collection_record(
        collection, {"id": record_id, **fields}, base_dir=data_dir, roots=[])


def update(data_dir, record_id, collection="events", **changes):
    return object_records.update_collection_record(
        collection, record_id, changes, base_dir=data_dir, roots=[])


def rows(data_dir, collection="events"):
    return object_records.read_collection_records(collection, base_dir=data_dir, roots=[])


def ids(data_dir, collection="events"):
    return [row["id"] for row in rows(data_dir, collection)]


@pytest.fixture(params=["classic", "append"])
def storage(request):
    return request.param


# --- the declaration ------------------------------------------------------------


def test_the_schema_keeps_a_unique_declaration_in_canonical_form():
    schema = object_schemas.normalize_schema("events", {
        "name": "events", "fields": FIELDS,
        "unique": [{"fields": ["event_id"], "scope": ["owner_id"]},
                   {"fields": ["code"], "ignore_case": True, "message": "Code taken."}]})
    assert schema["unique"] == [
        {"fields": ["event_id"], "scope": ["owner_id"], "ignore_case": False},
        {"fields": ["code"], "scope": [], "ignore_case": True, "message": "Code taken."},
    ]


def test_a_schema_without_the_key_has_no_constraints():
    assert "unique" not in object_schemas.normalize_schema(
        "events", {"name": "events", "fields": FIELDS})


@pytest.mark.parametrize("unique", [
    {"fields": ["event_id"]},                      # not a list of constraints
    ["event_id"],                                  # a bare name: one constraint or two? refuse
    [["owner_id", "event_id"]],                    # a bare list, same ambiguity
    [{}],                                          # no key
    [{"fields": []}],
    [{"fields": "event_id"}],
    [{"fields": ["event_id"], "scope": "owner_id"}],
    [{"fields": ["event_id"], "unknown": True}],   # a typo must not be silently ignored
    [{"fields": ["event_id"], "ignore_case": "yes"}],
    [{"fields": ["event_id"], "message": 7}],
    [{"fields": ["id"]}],                          # id is unique already
    [{"fields": ["event_id", "event_id"]}],
    [{"fields": ["event_id"], "scope": ["event_id"]}],
    [{"fields": ["not a field name"]}],
    [{"fields": ["total"]}],                       # computed: the server writes it
    [{"fields": ["tag"]}],                         # store: extra is not a column
], ids=lambda value: json.dumps(value))
def test_a_malformed_unique_declaration_is_refused_not_ignored(unique):
    """A constraint the platform cannot enforce must fail the schema, never
    load as "no constraint": the collection would look protected and not be."""
    fields = FIELDS + [{"name": "total", "type": "computed", "formula": "quantity * 2"},
                       {"name": "tag", "type": "text", "store": "extra"}]
    with pytest.raises(ValueError):
        object_schemas.normalize_schema(
            "events", {"name": "events", "fields": fields, "unique": unique})


# --- create ---------------------------------------------------------------------


def test_a_second_record_with_the_same_key_is_refused_and_nothing_is_written(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1", quantity="10")

    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        create(data_dir, "e2", owner_id="ann", event_id="evt-1", quantity="10")

    error = refusal.value
    assert isinstance(error, ValueError)
    assert (error.collection, error.fields, error.scope) == ("events", ["event_id"], ["owner_id"])
    assert error.existing_id == "e1"
    assert "event_id" in str(error) and "owner_id" in str(error)
    assert ids(data_dir) == ["e1"]
    changes = object_record_changes.list_record_changes("events", base_dir=data_dir)["changes"]
    assert [(c["record_id"], c["action"]) for c in changes] == [("e1", "create")]


def test_the_scope_narrows_the_constraint(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1")
    create(data_dir, "e2", owner_id="bob", event_id="evt-1")   # another owner: fine
    create(data_dir, "e3", owner_id="ann", event_id="evt-2")   # another key: fine
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e4", owner_id="bob", event_id="evt-1")
    assert ids(data_dir) == ["e1", "e2", "e3"]


def test_a_blank_key_is_exempt_but_a_blank_scope_is_a_value(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    # No event id: not a collision, however many there are.
    create(data_dir, "e1", owner_id="ann")
    create(data_dir, "e2", owner_id="ann", event_id="")
    create(data_dir, "e3", owner_id="ann", event_id="   ")
    # No owner (an admin-token write is not owner-stamped): the key still
    # has to be unique among ownerless rows, or the scope would be a hole.
    create(data_dir, "e4", event_id="evt-1")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e5", event_id="evt-1")
    assert ids(data_dir) == ["e1", "e2", "e3", "e4"]


def test_values_are_compared_trimmed_and_case_only_when_asked(tmp_path, storage):
    data_dir = stage(tmp_path, [{"fields": ["code"], "ignore_case": True},
                                {"fields": ["event_id"]}], storage=storage)
    create(data_dir, "w1", code="gc-abc", event_id="Evt")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "w2", code="  GC-ABC ")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "w3", event_id=" Evt ")
    create(data_dir, "w4", event_id="evt")     # case-sensitive unless ignore_case
    assert ids(data_dir) == ["w1", "w4"]


def test_a_key_of_several_fields_collides_only_when_all_match(tmp_path, storage):
    data_dir = stage(tmp_path, [{"fields": ["owner_id", "event_id", "code"]}], storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="x", code="1")
    create(data_dir, "e2", owner_id="ann", event_id="x", code="2")
    create(data_dir, "e3", owner_id="ann", event_id="x")        # a blank part: exempt
    create(data_dir, "e4", owner_id="ann", event_id="x")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e5", owner_id="ann", event_id="x", code="1")
    assert ids(data_dir) == ["e1", "e2", "e3", "e4"]


def test_every_constraint_is_checked_and_the_error_names_the_one_that_failed(tmp_path):
    data_dir = stage(tmp_path, [{"fields": ["event_id"]},
                                {"fields": ["code"], "message": "That code is taken."}])
    create(data_dir, "e1", event_id="evt-1", code="A")
    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        create(data_dir, "e2", event_id="evt-2", code="A")
    assert refusal.value.fields == ["code"]
    assert str(refusal.value) == "That code is taken."


def test_a_collection_without_constraints_builds_no_index(tmp_path, monkeypatch):
    data_dir = stage(tmp_path, [])
    built = []
    real = object_records._build_unique_map
    monkeypatch.setattr(object_records, "_build_unique_map",
                        lambda *args, **kwargs: built.append(1) or real(*args, **kwargs))
    create(data_dir, "e1", event_id="evt-1")
    create(data_dir, "e2", event_id="evt-1")
    update(data_dir, "e2", event_id="evt-1")
    object_records.delete_collection_record("events", "e1", base_dir=data_dir, roots=[])
    assert built == []


# --- update and delete ------------------------------------------------------------


def test_an_update_cannot_take_a_key_another_record_holds(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1")
    create(data_dir, "e2", owner_id="ann", event_id="evt-2", quantity="5")

    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        update(data_dir, "e2", event_id="evt-1")
    assert refusal.value.existing_id == "e1"
    # ...nor by moving into the scope where the key is taken.
    create(data_dir, "e3", owner_id="bob", event_id="evt-1")
    with pytest.raises(object_records.UniqueConstraintError):
        update(data_dir, "e3", owner_id="ann")

    stored = {row["id"]: row for row in rows(data_dir)}
    assert (stored["e2"]["event_id"], stored["e3"]["owner_id"]) == ("evt-2", "bob")
    changes = object_record_changes.list_record_changes("events", base_dir=data_dir)["changes"]
    assert [c["action"] for c in changes] == ["create", "create", "create"]


def test_a_record_may_keep_its_own_key_and_change_everything_else(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1", quantity="1")
    assert update(data_dir, "e1", quantity="2")["quantity"] == "2"
    assert update(data_dir, "e1", event_id="evt-1", quantity="3")["quantity"] == "3"
    assert update(data_dir, "e1", event_id=" evt-1 ")["event_id"] == " evt-1 "


def test_a_key_given_up_by_an_update_or_a_delete_is_free_again(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1")
    update(data_dir, "e1", event_id="evt-9")
    create(data_dir, "e2", owner_id="ann", event_id="evt-1")      # e1 let go of it
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e3", owner_id="ann", event_id="evt-9")  # e1 holds this now

    object_records.delete_collection_record("events", "e1", base_dir=data_dir, roots=[])
    create(data_dir, "e3", owner_id="ann", event_id="evt-9")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e4", owner_id="ann", event_id="evt-1")  # e2 still holds it
    assert ids(data_dir) == ["e2", "e3"]


# --- data that was already there -------------------------------------------------


def stage_with_legacy_duplicates(tmp_path, storage=None):
    """Two rows already share a key: the constraint was declared afterwards."""
    data_dir = stage(tmp_path, [], storage=storage)
    create(data_dir, "old1", owner_id="ann", event_id="evt-1", quantity="1")
    create(data_dir, "old2", owner_id="ann", event_id="evt-1", quantity="2")
    create(data_dir, "old3", owner_id="ann", event_id="evt-2")
    return stage(tmp_path, PER_OWNER, storage=storage)


def test_declaring_a_constraint_over_existing_duplicates_stops_new_ones_only(tmp_path, storage):
    """The platform does not pick a winner among rows it did not write. They
    stay, stay editable, and no THIRD holder of the key may arrive."""
    data_dir = stage_with_legacy_duplicates(tmp_path, storage)

    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "new1", owner_id="ann", event_id="evt-1")
    with pytest.raises(object_records.UniqueConstraintError):
        update(data_dir, "old3", event_id="evt-1")
    assert update(data_dir, "old2", quantity="20")["quantity"] == "20"   # key untouched

    # Deleting one duplicate does not free a key the other still holds.
    object_records.delete_collection_record("events", "old1", base_dir=data_dir, roots=[])
    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        create(data_dir, "new1", owner_id="ann", event_id="evt-1")
    assert refusal.value.existing_id == "old2"
    object_records.delete_collection_record("events", "old2", base_dir=data_dir, roots=[])
    create(data_dir, "new1", owner_id="ann", event_id="evt-1")


def test_existing_duplicates_can_be_listed_before_or_after_declaring(tmp_path):
    data_dir = stage_with_legacy_duplicates(tmp_path)
    assert object_records.find_unique_violations("events", base_dir=data_dir, roots=[]) == [
        {"fields": ["event_id"], "scope": ["owner_id"],
         "values": {"event_id": "evt-1", "owner_id": "ann"}, "ids": ["old1", "old2"]},
    ]
    object_records.delete_collection_record("events", "old2", base_dir=data_dir, roots=[])
    assert object_records.find_unique_violations("events", base_dir=data_dir, roots=[]) == []


# --- the index is kept, not rebuilt ------------------------------------------------


def count_builds(monkeypatch):
    built = []
    real = object_records._build_unique_map
    monkeypatch.setattr(object_records, "_build_unique_map",
                        lambda *args, **kwargs: built.append(1) or real(*args, **kwargs))
    return built


def test_a_run_of_writes_builds_the_index_once_not_once_per_write(tmp_path, storage, monkeypatch):
    """The check must not scan the collection on every write: that turns an
    O(1) append into O(n) and a bulk load into O(n^2)."""
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "seed", owner_id="ann", event_id="seed")
    object_records._UNIQUE_INDEX.clear()
    built = count_builds(monkeypatch)

    for n in range(40):
        create(data_dir, f"e{n}", owner_id="ann", event_id=f"evt-{n}")
    update(data_dir, "e3", event_id="evt-moved")
    object_records.delete_collection_record("events", "e4", base_dir=data_dir, roots=[])
    for n in (3, 4):
        create(data_dir, f"again{n}", owner_id="ann", event_id=f"evt-{n}")
    for n in (5, 6):
        with pytest.raises(object_records.UniqueConstraintError):
            create(data_dir, f"dup{n}", owner_id="ann", event_id=f"evt-{n}")

    assert built == [1]            # one constraint, built once
    assert len(ids(data_dir)) == 42


def test_a_write_that_takes_no_key_does_not_build_the_index(tmp_path, storage, monkeypatch):
    """A status flip or a rollup recompute on a constrained collection must
    not pay for an index it has no question to ask of -- that matters when
    several processes take turns writing, since each one's index is stale
    after the other's write."""
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1")
    create(data_dir, "e2", owner_id="ann", event_id="evt-2")
    object_records._UNIQUE_INDEX.clear()
    built = count_builds(monkeypatch)

    update(data_dir, "e1", quantity="7")
    create(data_dir, "e3", owner_id="ann")                  # no key at all
    object_records.delete_collection_record("events", "e2", base_dir=data_dir, roots=[])
    assert built == []

    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e4", owner_id="ann", event_id="evt-1")
    create(data_dir, "e5", owner_id="ann", event_id="evt-2")   # freed by the delete above
    assert built == [1]


def test_a_collection_too_large_to_cache_is_still_enforced_without_a_fold_per_write(
        tmp_path, monkeypatch):
    """Over DBBASIC_RECORDS_CACHE_MAX_ROWS an append collection is never in
    the records cache (writes resolve ids through the offset sidecar). The
    constraint still holds, and still costs one build, not one per write."""
    monkeypatch.setenv(object_records.RECORDS_CACHE_MAX_ROWS_ENV, "5")
    data_dir = stage(tmp_path, PER_OWNER, storage="append")
    for n in range(12):
        create(data_dir, f"e{n}", owner_id="ann", event_id=f"evt-{n}")
    object_records._UNIQUE_INDEX.clear()
    object_records._RECORDS_CACHE.clear()
    built = count_builds(monkeypatch)
    folds = []
    real_parse = object_records._parse_records_file
    monkeypatch.setattr(object_records, "_parse_records_file",
                        lambda *args, **kwargs: folds.append(1) or real_parse(*args, **kwargs))

    for n in range(12, 30):
        create(data_dir, f"e{n}", owner_id="ann", event_id=f"evt-{n}")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "dup", owner_id="ann", event_id="evt-7")
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "dup", owner_id="ann", event_id="evt-25")

    assert built == [1]
    assert len(folds) == 1         # the one build; no write after it folded the file
    assert len(ids(data_dir)) == 30


_OTHER_PROCESS = """\
import sys
sys.path.insert(0, sys.argv[1])
import object_records
try:
    object_records.create_collection_record(
        "events", {"id": sys.argv[3], "owner_id": "ann", "event_id": sys.argv[4]},
        base_dir=sys.argv[2], roots=[])
    print("created")
except object_records.UniqueConstraintError:
    print("refused")
"""


def in_another_process(tmp_path, data_dir, record_id, event_id):
    script = tmp_path / "_other_process.py"
    script.write_text(_OTHER_PROCESS)
    done = subprocess.run(
        [sys.executable, str(script), REPO_ROOT, str(data_dir), record_id, event_id],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_write_by_another_process_is_seen_by_this_ones_index(tmp_path, storage):
    """The worker pool and the daemon write the same files from their own
    processes. This process's index is only good for the file it describes."""
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1")      # index is warm here

    assert in_another_process(tmp_path, data_dir, "e2", "evt-2") == "created"
    assert in_another_process(tmp_path, data_dir, "e3", "evt-1") == "refused"

    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e4", owner_id="ann", event_id="evt-2")  # written over there
    create(data_dir, "e5", owner_id="ann", event_id="evt-5")
    assert in_another_process(tmp_path, data_dir, "e6", "evt-5") == "refused"
    assert ids(data_dir) == ["e1", "e2", "e5"]


def test_a_changed_declaration_is_enforced_from_the_next_write(tmp_path):
    data_dir = stage(tmp_path, PER_OWNER)
    create(data_dir, "e1", owner_id="ann", event_id="evt-1", code="A")
    create(data_dir, "e2", owner_id="bob", event_id="evt-1", code="A")   # per owner: fine
    stage(tmp_path, [{"fields": ["code"]}])
    with pytest.raises(object_records.UniqueConstraintError):
        create(data_dir, "e3", owner_id="cat", event_id="evt-3", code="A")
    create(data_dir, "e4", owner_id="ann", event_id="evt-1", code="B")   # old rule is gone


# --- the race this exists for ------------------------------------------------------


def test_threads_racing_real_creates_of_one_key_land_exactly_one(tmp_path, storage):
    """Sixteen writers, one key, released together, for several keys in a
    row. Without the check inside the lock every one of them would pass a
    read-then-write duplicate test."""
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    writers, rounds = 16, 6
    outcomes = []

    for round_number in range(rounds):
        barrier = threading.Barrier(writers)

        def attempt(n, round_number=round_number, barrier=barrier):
            barrier.wait()
            try:
                create(data_dir, f"r{round_number}-w{n}", owner_id="ann",
                       event_id=f"evt-{round_number}")
                outcomes.append((round_number, "created"))
            except object_records.UniqueConstraintError:
                outcomes.append((round_number, "refused"))
            except Exception as exc:  # noqa: BLE001 - reported below
                outcomes.append((round_number, f"crashed: {exc!r}"))

        threads = [threading.Thread(target=attempt, args=(n,)) for n in range(writers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

    for round_number in range(rounds):
        results = sorted(what for r, what in outcomes if r == round_number)
        assert results == ["created"] + ["refused"] * (writers - 1), results
    stored = rows(data_dir)
    assert sorted(row["event_id"] for row in stored) == sorted(f"evt-{n}" for n in range(rounds))


def test_threads_racing_updates_onto_one_key_land_exactly_one(tmp_path, storage):
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    writers = 12
    for n in range(writers):
        create(data_dir, f"e{n}", owner_id="ann", event_id=f"own-{n}")
    barrier = threading.Barrier(writers)
    outcomes = []

    def attempt(n):
        barrier.wait()
        try:
            update(data_dir, f"e{n}", event_id="contested")
            outcomes.append("updated")
        except object_records.UniqueConstraintError:
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(outcomes) == ["refused"] * (writers - 1) + ["updated"]
    assert [row["event_id"] for row in rows(data_dir)].count("contested") == 1


_RACER = """\
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import object_records
data_dir, who, keys, barrier = sys.argv[2], sys.argv[3], int(sys.argv[4]), Path(sys.argv[5])
while not barrier.exists():
    time.sleep(0.001)
created = 0
for n in range(keys):
    try:
        object_records.create_collection_record(
            "events", {"id": f"{who}-{n}", "owner_id": "ann", "event_id": f"evt-{n}"},
            base_dir=data_dir, roots=[])
        created += 1
    except object_records.UniqueConstraintError:
        pass
print(created)
"""


def test_processes_racing_real_creates_of_the_same_keys_land_each_key_once(tmp_path, storage):
    """Separate interpreters, cold caches, nothing shared but the files:
    the shape of a worker pool, or of the server and the daemon. Each of
    six processes tries to create the same forty keys."""
    data_dir = stage(tmp_path, PER_OWNER, storage=storage)
    script = tmp_path / "_racer.py"
    script.write_text(_RACER)
    barrier = tmp_path / "go"
    processes, keys = 6, 40
    running = [
        subprocess.Popen(
            [sys.executable, str(script), REPO_ROOT, str(data_dir), f"p{p}", str(keys), str(barrier)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for p in range(processes)
    ]
    time.sleep(0.5)                 # let every interpreter reach its wait
    barrier.write_text("go")
    created = []
    for process in running:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, err
        created.append(int(out.strip()))

    object_records._RECORDS_CACHE.clear()
    stored = rows(data_dir)
    assert sorted(row["event_id"] for row in stored) == sorted(f"evt-{n}" for n in range(keys))
    assert sum(created) == keys, created
    assert object_records.find_unique_violations("events", base_dir=data_dir, roots=[]) == []


# --- over HTTP ---------------------------------------------------------------------


def http_site(tmp_path, monkeypatch, unique=PER_OWNER):
    data_dir = stage(tmp_path, unique)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    enable_admin_token(monkeypatch)
    return data_dir


def post(record):
    return request("/collections/events/records", method="POST",
                   body=json.dumps(record).encode("utf-8"), headers=AUTH)


def put(record_id, changes):
    return request(f"/collections/events/records/{record_id}", method="PUT",
                   body=json.dumps(changes).encode("utf-8"), headers=AUTH)


def test_a_violation_over_http_is_a_409_that_names_the_fields_and_no_other_record(
        tmp_path, monkeypatch):
    data_dir = http_site(tmp_path, monkeypatch)
    assert post({"id": "secret-row-id", "owner_id": "ann", "event_id": "evt-1"})[0] == 201

    status, _, payload = post({"id": "e2", "owner_id": "ann", "event_id": "evt-1"})

    assert status == 409
    assert payload["status"] == "error"
    assert payload["code"] == "unique_violation"
    assert payload["fields"] == ["event_id"]
    assert payload["scope"] == ["owner_id"]
    assert "event_id" in payload["error"]
    # The caller may not be allowed to read the record that holds the key.
    assert "secret-row-id" not in json.dumps(payload)
    assert ids(data_dir) == ["secret-row-id"]


def test_an_update_violation_over_http_is_the_same_409(tmp_path, monkeypatch):
    data_dir = http_site(tmp_path, monkeypatch)
    assert post({"id": "e1", "owner_id": "ann", "event_id": "evt-1"})[0] == 201
    assert post({"id": "e2", "owner_id": "ann", "event_id": "evt-2"})[0] == 201

    status, _, payload = put("e2", {"event_id": "evt-1"})

    assert (status, payload["code"], payload["fields"]) == (409, "unique_violation", ["event_id"])
    assert [row["event_id"] for row in rows(data_dir)] == ["evt-1", "evt-2"]
    assert put("e2", {"quantity": "4"})[0] == 200


def test_two_overlapping_http_creates_of_one_key_land_once(tmp_path, monkeypatch):
    """The window the hooks could not close, made deterministic the way
    tests/test_findings_money_gates.py does it: request B runs start to
    finish after request A has passed every pre-lock gate and before A
    persists. B lands; A, arriving at the lock second, is refused."""
    data_dir = http_site(tmp_path, monkeypatch)
    real = object_records.create_collection_record
    state = {"armed": True, "second": None}

    def create_with_overlap(name, record, *args, **kwargs):
        if name == "events" and state["armed"]:
            state["armed"] = False
            worker = threading.Thread(target=lambda: state.__setitem__(
                "second", post({"id": "b", "owner_id": "ann", "event_id": "evt-1"})))
            worker.start()
            worker.join(timeout=30)
        return real(name, record, *args, **kwargs)

    monkeypatch.setattr(object_records, "create_collection_record", create_with_overlap)
    first = post({"id": "a", "owner_id": "ann", "event_id": "evt-1"})

    assert state["second"] is not None, "request B never ran inside request A"
    assert sorted([first[0], state["second"][0]]) == [201, 409]
    assert first[2]["code"] == "unique_violation"
    assert ids(data_dir) == ["b"]
