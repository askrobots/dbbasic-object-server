"""Schema `locked_checks`: a read-only check object_records calls inside the
write lock, for every writer, with the collections it reads held still.

The platform half of the payments/refunds ceilings
(tests/test_money_gates_locked_ceilings.py is the money half). Everything
here runs against a toy package written into tmp_path, so what is pinned is
the mechanism, not app-payments:

    budgets  (id, cap, spent = rollup sum of spends, tag_count = rollup count of tags)
    spends   (id, budget_id, amount)  check "within_cap"  reads budgets      lock "budget"
    budgets                           check "cap_covers"  reads spends       lock "budget"
    tags     (id, budget_id)          check "few_tags"    reads budgets      lock "tagging"

so a write to budgets takes two check locks (budget, tagging), a write to
tags takes both as well (its own, plus its rollup parent's), and a spend
takes one -- the shapes a lock order has to get right.

What is claimed, each against the files:

  * every writer meets the check: storage-level creates, updates, deletes,
    selected by `on`, refused before anything is written or logged;
  * a check fails closed: it raises, says 503, answers outside its contract,
    is not installed, or tries to write or run an object -- nothing lands;
  * what it reads cannot move under it: a write to a `reads` collection
    waits for the check's write to finish;
  * no deadlock: separate processes writing every collection in random
    order, rollups included, all finish and leave every invariant true;
  * the rest of the platform does not route around it: retention refuses
    a covered collection, and a package's seed rows are each checked.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import object_packages
import object_records
import object_record_changes
import object_schemas

REPO_ROOT = Path(__file__).resolve().parents[1]

CHECKS = '''\
import time
import object_records


def _sum(base, collection, field, key, value):
    return sum(int(row.get(field) or 0)
               for row in object_records.read_collection_records(collection, base_dir=base)
               if row.get(key) == value)


def LOCKED_CHECK(request):
    """spends: what a budget has spent stays within its cap."""
    record, base = request["record"], request["base_dir"]
    if request["action"] == "delete":
        return None
    budget = object_records.get_collection_record("budgets", record["budget_id"], base_dir=base)
    others = sum(int(row.get("amount") or 0)
                 for row in object_records.read_collection_records("spends", base_dir=base)
                 if row.get("budget_id") == record["budget_id"] and row["id"] != record["id"])
    if others + int(record["amount"]) > int(budget["cap"]):
        return {"error": f"over the cap of {budget['cap']} ({others} already spent)"}
    return None


def CAP_COVERS(request):
    """budgets: a cap is never lowered below what has been spent."""
    if request["action"] == "delete":
        return None
    record, base = request["record"], request["base_dir"]
    spent = _sum(base, "spends", "amount", "budget_id", record["id"])
    if int(record.get("cap") or 0) < spent:
        return {"error": f"{spent} is already spent", "status": 409}
    return None


def FEW_TAGS(request):
    if request["action"] != "create":
        return None
    record, base = request["record"], request["base_dir"]
    object_records.get_collection_record("budgets", record["budget_id"], base_dir=base)
    count = sum(1 for row in object_records.read_collection_records("tags", base_dir=base)
                if row.get("budget_id") == record["budget_id"])
    if count >= 5:
        return {"error": "five tags is enough"}
    return None


def RAISES(request):
    raise OSError("simulated: budgets is unreadable")


def SAYS_UNAVAILABLE(request):
    return {"error": "budgets could not be read", "status": 503}


def ANSWERS_NONSENSE(request):
    return {"record": request["record"]}


def SAYS_OK(request):
    return {"ok": True}


def WRITES(request):
    object_records.create_collection_record(
        "tags", {"id": "smuggled", "budget_id": request["record"]["budget_id"]},
        base_dir=request["base_dir"])
    return None


def RUNS_AN_OBJECT(request):
    import object_execution, python_object_runtime
    object_execution.execute_object(python_object_runtime.PythonObjectRuntime(),
                                    object_execution.ObjectExecutionRequest("hook_checks"))
    return None


def SLOW(request):
    import pathlib
    started = pathlib.Path(request["base_dir"]) / "check-started"
    started.write_text("1")
    time.sleep(0.4)
    return LOCKED_CHECK(request)
'''


def _schema(name, fields, **extra):
    return {"name": name, "version": 1, "storage": "append",
            "fields": [{"name": "id"}, *fields], **extra}


def toy(tmp_path, monkeypatch, *, spends_check=None):
    """A data dir with the toy schemas and an object root with the checks."""
    data = tmp_path / "data"
    objects = tmp_path / "objects"
    (objects / "hook").mkdir(parents=True)
    (objects / "hook" / "checks.py").write_text(CHECKS)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects))
    monkeypatch.delenv("DBBASIC_OVERRIDES_DIR", raising=False)
    within_cap = {"name": "within_cap", "object": "hook_checks", "reads": ["budgets"],
                  "lock": "budget", "on": {"update": ["amount", "budget_id"], "delete": False},
                  **(spends_check or {})}
    schemas = [
        _schema("budgets", [
            {"name": "cap", "type": "integer"},
            {"name": "spent", "type": "computed",
             "rollup": {"collection": "spends", "fk_field": "budget_id", "op": "sum",
                        "field": "amount"}},
            {"name": "tag_count", "type": "computed",
             "rollup": {"collection": "tags", "fk_field": "budget_id", "op": "count"}},
        ], locked_checks=[{"name": "cap_covers", "object": "hook_checks", "function": "CAP_COVERS",
                           "reads": ["spends"], "lock": "budget", "on": {"update": ["cap"]}}]),
        _schema("spends", [{"name": "budget_id"}, {"name": "amount", "type": "integer"}],
                locked_checks=[within_cap]),
        _schema("tags", [{"name": "budget_id"}],
                locked_checks=[{"name": "few_tags", "object": "hook_checks",
                                "function": "FEW_TAGS", "reads": ["budgets"], "lock": "tagging"}]),
        _schema("memos", [{"name": "text"}]),
    ]
    for schema in schemas:
        object_schemas.replace_schema(schema["name"], schema, base_dir=data)
    # Past the schema index's 50 ms "changed a moment ago" margin, so writes
    # use the kept index (the path production takes) rather than the scan.
    time.sleep(0.06)
    for budget_id, cap in (("b1", 1000), ("b2", 500)):
        object_records.create_collection_record("budgets", {"id": budget_id, "cap": str(cap)},
                                                base_dir=data, actor="test")
    return data, objects


def spend(data, spend_id, amount, budget_id="b1"):
    return object_records.create_collection_record(
        "spends", {"id": spend_id, "budget_id": budget_id, "amount": str(amount)},
        base_dir=data, actor="test")


def spent(data, budget_id="b1"):
    return sum(int(row["amount"]) for row in object_records.read_collection_records(
        "spends", base_dir=data) if row["budget_id"] == budget_id)


# --- the declaration --------------------------------------------------------------


def test_a_declaration_normalizes_to_its_canonical_form():
    normalized = object_schemas.normalize_schema("spends", {
        "name": "spends", "fields": [{"name": "id"}],
        "locked_checks": [{"object": "hook_checks", "reads": ["budgets", "budgets", "a"]}]})
    assert normalized["locked_checks"] == [{
        "name": "hook_checks", "object": "hook_checks", "function": "LOCKED_CHECK",
        "reads": ["a", "budgets"], "lock": "spends",
        "on": {"create": True, "delete": True, "update": True}}]
    # A stored (normalized) schema normalizes to itself.
    again = object_schemas.normalize_schema("spends", normalized)
    assert again["locked_checks"] == normalized["locked_checks"]


@pytest.mark.parametrize("entry,complaint", [
    ("hook_checks", "must be an object"),
    ({"object": "hook_checks", "read": ["x"]}, "unknown keys: read"),
    ({"reads": ["x"]}, "'object'"),
    ({"object": "hook_checks", "function": "BEFORE_WRITE"}, "may not be BEFORE_WRITE"),
    ({"object": "hook_checks", "function": "POST"}, "may not be POST"),
    ({"object": "hook_checks", "reads": "budgets"}, "'reads'"),
    ({"object": "hook_checks", "reads": ["bad name"]}, "'reads'"),
    ({"object": "hook_checks", "lock": "Ledger"}, "'lock'"),
    ({"object": "hook_checks", "on": {"insert": True}}, "unknown keys: insert"),
    ({"object": "hook_checks", "on": {"update": []}}, "'on.update'"),
    ({"object": "hook_checks", "on": {"create": False, "update": False, "delete": False}},
     "selects no write"),
])
def test_an_unenforceable_declaration_is_refused_rather_than_loaded_as_no_check(entry, complaint):
    with pytest.raises(ValueError, match=complaint):
        object_schemas.normalize_schema("spends", {"name": "spends", "fields": [{"name": "id"}],
                                                   "locked_checks": [entry]})


def test_two_checks_may_not_share_a_name():
    with pytest.raises(ValueError, match="two checks are named"):
        object_schemas.normalize_schema("spends", {"name": "spends", "fields": [{"name": "id"}],
                                                   "locked_checks": [{"object": "hook_a"},
                                                                     {"object": "hook_a"}]})


# --- every writer meets it --------------------------------------------------------


def test_a_storage_level_write_is_checked_and_a_refusal_writes_and_logs_nothing(
        tmp_path, monkeypatch):
    data, _ = toy(tmp_path, monkeypatch)
    spend(data, "s1", 600)

    with pytest.raises(object_records.CheckRefusedError) as refused:
        spend(data, "s2", 500)
    assert (refused.value.status, refused.value.code, refused.value.check) == (
        409, "check_refused", "within_cap")
    assert "over the cap of 1000 (600 already spent)" in str(refused.value)
    assert [row["id"] for row in object_records.read_collection_records("spends", base_dir=data)] \
        == ["s1"]
    assert not object_record_changes.list_record_changes("spends", record_id="s2", base_dir=data)["changes"]
    spend(data, "s3", 400)
    assert spent(data) == 1000
    assert object_records.get_collection_record("budgets", "b1", base_dir=data)["spent"] == "1000"


def test_on_selects_which_writes_call_the_check(tmp_path, monkeypatch):
    data, objects = toy(tmp_path, monkeypatch)
    spend(data, "s1", 900)
    calls = objects / "calls"
    (objects / "hook" / "checks.py").write_text(CHECKS + f'''
_real = LOCKED_CHECK
def LOCKED_CHECK(request):
    with open({str(calls)!r}, "a") as out:
        out.write(request["action"] + "\\n")
    return _real(request)
''')

    object_records.update_collection_record("spends", "s1", {"note": "x"}, base_dir=data)
    object_records.delete_collection_record("spends", "s1", base_dir=data)
    assert not calls.exists()                     # an unlisted field; on.delete false
    spend(data, "s2", 100)
    object_records.update_collection_record("spends", "s2", {"amount": "200"}, base_dir=data)
    assert calls.read_text().split() == ["create", "update"]


def test_an_update_is_judged_against_the_row_under_the_lock(tmp_path, monkeypatch):
    data, _ = toy(tmp_path, monkeypatch)
    spend(data, "s1", 400)
    spend(data, "s2", 400)
    with pytest.raises(object_records.CheckRefusedError):
        object_records.update_collection_record("spends", "s1", {"amount": "700"}, base_dir=data)
    object_records.update_collection_record("spends", "s1", {"amount": "600"}, base_dir=data)
    assert spent(data) == 1000
    # A check declared on a collection a check READS: the cap cannot be cut
    # below what is spent, whoever writes it.
    with pytest.raises(object_records.CheckRefusedError, match="1000 is already spent"):
        object_records.update_collection_record("budgets", "b1", {"cap": "900"}, base_dir=data)


# --- it fails closed ----------------------------------------------------------------


@pytest.mark.parametrize("function,status,code", [
    ("RAISES", 503, "check_unavailable"),
    ("SAYS_UNAVAILABLE", 503, "check_unavailable"),
    ("ANSWERS_NONSENSE", 500, "check_failed"),
    ("SAYS_OK", 500, "check_failed"),
    ("WRITES", 500, "check_failed"),
    ("RUNS_AN_OBJECT", 500, "check_failed"),
    ("NOT_THERE", 503, "check_unavailable"),
])
def test_a_check_that_cannot_decide_refuses(tmp_path, monkeypatch, function, status, code):
    data, _ = toy(tmp_path, monkeypatch, spends_check={"function": function})
    with pytest.raises(object_records.CheckRefusedError) as refused:
        spend(data, "s1", 1)
    assert (refused.value.status, refused.value.code) == (status, code), str(refused.value)
    assert object_records.read_collection_records("spends", base_dir=data) == []
    assert object_records.read_collection_records("tags", base_dir=data) == []
    assert object_records.in_locked_check() is None


def test_a_check_object_that_is_not_installed_refuses(tmp_path, monkeypatch):
    data, objects = toy(tmp_path, monkeypatch)
    (objects / "hook" / "checks.py").unlink()
    with pytest.raises(object_records.CheckRefusedError) as refused:
        spend(data, "s1", 1)
    assert refused.value.status == 503 and "not installed" in str(refused.value)
    assert object_records.read_collection_records("spends", base_dir=data) == []


# --- what it reads cannot move under it ----------------------------------------------


def test_a_write_to_a_collection_the_check_reads_waits_for_the_checked_write(
        tmp_path, monkeypatch):
    """A spend of 900 is checked (slowly) against a 1000 cap; while the
    check runs, another thread cuts the cap to 500. The cut cannot land
    between the check's read and the spend's append: it waits, and is then
    judged against the spend that landed (and refused)."""
    data, _ = toy(tmp_path, monkeypatch, spends_check={"function": "SLOW"})
    started = data / "check-started"
    outcome = {}

    def cut():
        deadline = time.monotonic() + 5
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        begun = time.monotonic()
        try:
            object_records.update_collection_record("budgets", "b1", {"cap": "500"}, base_dir=data)
            outcome["cut"] = "landed"
        except object_records.CheckRefusedError as exc:
            outcome["cut"] = str(exc)
        outcome["waited"] = time.monotonic() - begun

    worker = threading.Thread(target=cut)
    worker.start()
    spend(data, "s1", 900)
    worker.join(timeout=10)

    assert outcome["waited"] > 0.2, outcome
    assert "900 is already spent" in outcome["cut"], outcome
    assert object_records.get_collection_record("budgets", "b1", base_dir=data)["cap"] == "1000"


def test_a_busy_check_lock_is_a_503_after_its_timeout_not_a_hang(tmp_path, monkeypatch):
    data, _ = toy(tmp_path, monkeypatch)
    monkeypatch.setenv(object_records.CHECK_LOCK_TIMEOUT_ENV, "0.2")
    result = {}
    with object_records._check_locks(["budget"], base_dir=data, collection="test"):
        worker = threading.Thread(target=lambda: result.update(
            outcome=_attempt(lambda: spend(data, "s1", 1))))
        worker.start()
        worker.join(timeout=10)
    assert result["outcome"] == (503, "check_unavailable"), result
    spend(data, "s1", 1)


def _attempt(write):
    try:
        write()
    except object_records.CheckRefusedError as exc:
        return exc.status, exc.code
    return "landed"


def test_a_check_lock_is_never_waited_for_under_a_file_lock(tmp_path, monkeypatch):
    """The order rule, enforced: a thread that holds a collection's file
    lock and asks for a check lock it does not hold is refused, never made
    to wait (that wait is the half of a deadlock this design rules out)."""
    data, _ = toy(tmp_path, monkeypatch)
    path = object_records.collection_records_file("memos", base_dir=data)
    with object_records._records_file_lock(path):
        with pytest.raises(object_records.CheckLockOrderError):
            with object_records._check_locks(["budget"], base_dir=data, collection="spends"):
                pass
    # Held already is fine (a rollup refresh nested in a write).
    with object_records._check_locks(["budget"], base_dir=data, collection="spends"):
        with object_records._records_file_lock(path):
            with object_records._check_locks(["budget"], base_dir=data, collection="budgets"):
                pass


def test_a_rollup_refresh_runs_under_the_locks_its_write_planned(tmp_path, monkeypatch):
    """tags is guarded by "tagging"; its rollup parent budgets by "budget"
    and "tagging". A tag write takes both up front, so the refresh of
    budgets.tag_count nested inside it finds them held -- the count is
    right, which it would not be if the nested write had been refused."""
    data, _ = toy(tmp_path, monkeypatch)
    for n in range(3):
        object_records.create_collection_record("tags", {"id": f"t{n}", "budget_id": "b1"},
                                                base_dir=data)
    budget = object_records.get_collection_record("budgets", "b1", base_dir=data)
    assert budget["tag_count"] == "3"
    locks, _parents = object_records._write_plan("tags", base_dir=data, roots=None)
    assert locks == ("budget", "tagging")


def test_an_unrelated_schema_that_does_not_load_keeps_the_plan_and_the_refresh(tmp_path, monkeypatch):
    """With a broken schema file nothing is indexed and the write plans from
    the scan. The scan skips the broken file (it used to raise after the
    row had landed), so the plan still names budgets as the parent and
    takes its "budget" lock, and the nested refresh runs under it."""
    data, _ = toy(tmp_path, monkeypatch)
    (data / "schemas" / "scratch_things.json").write_text("{ this is not json")
    assert object_records._schema_write_indexes(data, None) is None
    locks, parents = object_records._write_plan("tags", base_dir=data, roots=None)
    assert locks == ("budget", "tagging")
    assert [name for name, _specs in parents] == ["budgets"]
    object_records.create_collection_record("tags", {"id": "t0", "budget_id": "b1"}, base_dir=data)
    budget = object_records.get_collection_record("budgets", "b1", base_dir=data)
    assert budget["tag_count"] == "1"


_WORKER = """\
import os, random, sys, time
repo, data, objects, who, ops, barrier = sys.argv[1:7]
sys.path.insert(0, repo)
os.environ["DBBASIC_DATA_DIR"] = data
os.environ["DBBASIC_OBJECTS_DIR"] = objects
import object_records
random.seed(who)
while not os.path.exists(barrier):
    time.sleep(0.001)
done = refused = 0
for n in range(int(ops)):
    budget = random.choice(("b1", "b2"))
    kind = random.choice(("spend", "spend", "respend", "cap", "tag", "memo", "unspend"))
    try:
        if kind == "spend":
            object_records.create_collection_record(
                "spends", {"id": f"{who}-{n}", "budget_id": budget,
                           "amount": str(random.choice((30, 70, 110)))}, base_dir=data)
        elif kind == "respend":
            mine = [r for r in object_records.read_collection_records("spends", base_dir=data)
                    if r["id"].startswith(who)]
            if mine:
                object_records.update_collection_record(
                    "spends", random.choice(mine)["id"],
                    {"amount": str(random.choice((10, 150)))}, base_dir=data)
        elif kind == "unspend":
            mine = [r for r in object_records.read_collection_records("spends", base_dir=data)
                    if r["id"].startswith(who)]
            if mine:
                object_records.delete_collection_record("spends", random.choice(mine)["id"],
                                                        base_dir=data)
        elif kind == "cap":
            object_records.update_collection_record(
                "budgets", budget, {"cap": str(random.choice((300, 600, 900, 1200)))}, base_dir=data)
        elif kind == "tag":
            object_records.create_collection_record(
                "tags", {"id": f"{who}-t{n}", "budget_id": budget}, base_dir=data)
        else:
            object_records.create_collection_record("memos", {"id": f"{who}-m{n}", "text": "x"},
                                                    base_dir=data)
        done += 1
    except object_records.CheckRefusedError as exc:
        assert exc.status == 409, str(exc)
        refused += 1
print(done, refused)
"""


def test_processes_writing_every_collection_at_once_never_deadlock_and_keep_every_invariant(
        tmp_path, monkeypatch):
    """Six processes, eighty random writes each, over all four collections:
    spends (lock budget; rollup into budgets), budgets (budget + tagging),
    tags (tagging; rollup into budgets, so budget + tagging), memos (none).
    Every process must finish -- a deadlock is a timeout here -- and the
    files must say: no budget over its cap, no budget with more than five
    tags, and the rollups equal to what they summarize."""
    data, objects = toy(tmp_path, monkeypatch)
    script = tmp_path / "_worker.py"
    script.write_text(_WORKER)
    barrier = tmp_path / "go"
    running = [subprocess.Popen(
        [sys.executable, str(script), str(REPO_ROOT), str(data), str(objects), f"w{p}", "80",
         str(barrier)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for p in range(6)]
    time.sleep(0.5)
    barrier.write_text("go")
    totals = [0, 0]
    try:
        for process in running:
            out, err = process.communicate(timeout=120)
            assert process.returncode == 0, err
            done, refused = map(int, out.split())
            totals[0] += done
            totals[1] += refused
    finally:
        for process in running:
            if process.poll() is None:
                process.kill()

    assert totals[0] > 100 and totals[1] > 0, totals   # it raced, and the checks said no
    object_records._RECORDS_CACHE.clear()
    spends = object_records.read_collection_records("spends", base_dir=data)
    tags = object_records.read_collection_records("tags", base_dir=data)
    for budget in object_records.read_collection_records("budgets", base_dir=data):
        mine = sum(int(row["amount"]) for row in spends if row["budget_id"] == budget["id"])
        count = sum(1 for row in tags if row["budget_id"] == budget["id"])
        assert mine <= int(budget["cap"]), (budget, mine)
        assert count <= 5, (budget, count)
        assert budget["spent"] == str(mine) and budget["tag_count"] == str(count), budget


# --- nothing routes around it ---------------------------------------------------------


def test_retention_refuses_a_collection_a_check_guards_or_reads(tmp_path, monkeypatch):
    data, _ = toy(tmp_path, monkeypatch)
    spend(data, "s1", 1)
    for collection in ("spends", "budgets", "tags"):
        with pytest.raises(ValueError, match="locked check"):
            object_records.prune_collection_records(collection, keep_newer_than="2999-01-01",
                                                    base_dir=data)
    object_records.prune_collection_records("memos", keep_newer_than="2999-01-01", base_dir=data)


def test_a_fresh_seed_of_a_checked_collection_is_written_row_by_row(tmp_path, monkeypatch):
    """A seed file is normally copied whole into a collection that has no
    records yet. Into a collection with locked checks, each row is a write
    the checks decide: here the third seeded spend would take b1 past its
    cap and is refused, and the install says so."""
    data, objects = toy(tmp_path, monkeypatch)
    package = tmp_path / "packages" / "toy-spends"
    (package / "seed").mkdir(parents=True)
    (package / "schemas").mkdir()
    (package / "objects" / "hook").mkdir(parents=True)
    (package / "objects" / "hook" / "checks.py").write_text(CHECKS)
    spends_schema = object_schemas.get_schema("spends", base_dir=data)
    # A stored schema carries what the normalizer adds (`source`,
    # `field_count`); a package declaration is DRON, which has neither.
    spends_schema = {k: v for k, v in spends_schema.items() if k not in ("source", "field_count")}
    (package / "schemas" / "spends.json").write_text(json.dumps(spends_schema))
    (package / "seed" / "spends.tsv").write_text(
        "id\tbudget_id\tamount\nseed1\tb1\t600\nseed2\tb1\t300\nseed3\tb1\t200\n")
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "toy-spends", "name": "Toy", "version": "0.1.0", "description": "test",
        "compatibility": {"dbbasic_object_server": ">=0.1.0"}, "dependencies": [],
        "objects": [{"id": "hook_checks", "path": "objects/hook/checks.py"}],
        "schemas": [{"collection": "spends", "path": "schemas/spends.json"}],
        "permissions": [], "seed": [{"collection": "spends", "path": "seed/spends.tsv"}],
        "migrations": []}))
    (data / "schemas" / "spends.json").unlink()      # the package installs it fresh

    result = object_packages.install_package("toy-spends", root=tmp_path / "packages",
                                             base_dir=data, object_roots=[objects],
                                             allow_replace=True, force=True)

    (seed,) = result["seed"]
    assert seed["added"] == 2 and [row["id"] for row in seed["rejected"]] == ["seed3"], seed
    assert seed["rejected"][0]["code"] == "check_refused"
    assert spent(data) == 900
