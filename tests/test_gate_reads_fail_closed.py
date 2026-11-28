"""The shared read helpers gates lean on can be told to fail closed.

A gate that reads other records to decide ("is this bank line already on
file?", "does this date fall in a closed period?") has to do something when
the read itself fails. Five helpers in object_banking and object_finance
answered "nothing found" -- so with the ledger unreadable the duplicate gate
passed the duplicate, and with fin_closed_periods unreadable the period
lock let a journal into settled books. A gate that passes because it could
not look is not a gate.

Each helper now takes `strict=True`:

  * a real read failure RAISES (whatever the read raised), so the caller
    refuses -- a hook that lets it propagate is a 500 and no write;
  * a collection that is simply NOT INSTALLED is still "no rows", because
    that is a true answer, not an unknown one: nothing can be on file in a
    collection that does not exist.

The default (`strict=False`) is unchanged, deliberately: three of these are
called by importer actions after they have already written an import row,
where an exception today would leave exactly the half-written state another
finding describes. Each caller has to be moved to strict with its own
error handling; this file pins both behaviours so that move is a one-word
change per call site.

The failure is injected the way tests/test_findings_money_gates.py does it
-- the helper's own call to object_records.read_collection_records raises --
which also pins that each helper still makes that call ITSELF: those tests
identify the caller by stack frame.
"""

import sys

import pytest
from conftest import schema_header, stage_collection

import object_banking
import object_finance
import object_records


def add_rows(records_path, package, collection, *rows):
    names = schema_header(package, collection).rstrip("\n").split("\t")
    with records_path.open("a") as handle:
        for row in rows:
            handle.write("\t".join(row.get(name, "") for name in names) + "\n")


@pytest.fixture
def data_dir(tmp_path):
    data = tmp_path / "data"
    lines = stage_collection(data, "app-banking", "bank_lines")
    add_rows(lines, "app-banking", "bank_lines",
             {"id": "l1", "bank_account_id": "bank-1", "posted_on": "2026-07-02",
              "amount_cents": "150000", "external_id": "FIT-1", "line_hash": "hash-1"})
    imports = stage_collection(data, "app-banking", "bank_statement_imports")
    add_rows(imports, "app-banking", "bank_statement_imports",
             {"id": "i1", "bank_account_id": "bank-1", "file_hash": "digest-1",
              "period_end": "2026-07-31", "status": "accepted"})
    periods = stage_collection(data, "app-finance", "fin_closed_periods")
    add_rows(periods, "app-finance", "fin_closed_periods",
             {"id": "p1", "start_date": "2025-01-01", "end_date": "2025-12-31",
              "owner_id": "ann"})
    return data


@pytest.fixture
def unreadable(monkeypatch):
    """Make reads of the named collections raise, and record who asked."""
    real = object_records.read_collection_records
    state = {"collections": set(), "callers": []}

    def read(name, *args, **kwargs):
        if name in state["collections"]:
            frame = sys._getframe(1)
            state["callers"].append((frame.f_code.co_filename.rsplit("/", 1)[-1],
                                     frame.f_code.co_name))
            raise OSError(f"simulated: {name} is unreadable")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(object_records, "read_collection_records", read)
    return state


# (the helper, how to call it, the collection it reads, what "found" looks like,
#  what the lenient answer is when the read fails)
CASES = [
    ("existing_line_keys",
     lambda base, **kw: object_banking.existing_line_keys("bank-1", base_dir=base, **kw),
     "bank_lines", ({"FIT-1"}, {"hash-1"}), (set(), set())),
    ("is_duplicate_line",
     lambda base, **kw: object_banking.is_duplicate_line(
         {"bank_account_id": "bank-1", "line_hash": "hash-1"}, base_dir=base, **kw),
     "bank_lines", True, False),
    ("find_import_by_file_hash",
     lambda base, **kw: (object_banking.find_import_by_file_hash(
         "bank-1", "digest-1", base_dir=base, **kw) or {}).get("id"),
     "bank_statement_imports", "i1", None),
    ("previous_import",
     lambda base, **kw: (object_banking.previous_import(
         "bank-1", base_dir=base, **kw) or {}).get("id"),
     "bank_statement_imports", "i1", None),
    ("closed_period_for",
     lambda base, **kw: (object_finance.closed_period_for(
         "2025-06-30", base_dir=base, owner_id="ann", **kw) or {}).get("id"),
     "fin_closed_periods", "p1", None),
]
IDS = [case[0] for case in CASES]


@pytest.mark.parametrize("name,call,collection,found,lenient", CASES, ids=IDS)
def test_with_a_readable_collection_strict_and_lenient_agree(
        data_dir, name, call, collection, found, lenient):
    assert call(data_dir) == found
    assert call(data_dir, strict=True) == found


@pytest.mark.parametrize("name,call,collection,found,lenient", CASES, ids=IDS)
def test_strict_raises_when_the_read_fails(
        data_dir, unreadable, name, call, collection, found, lenient):
    """Fail closed: the caller gets the failure, not "nothing found"."""
    unreadable["collections"].add(collection)
    with pytest.raises(OSError, match="unreadable"):
        call(data_dir, strict=True)
    # ...and the read that failed was the helper's own, made from its own
    # module (is_duplicate_line reads through existing_line_keys).
    module = "object_finance.py" if name == "closed_period_for" else "object_banking.py"
    reader = "existing_line_keys" if name == "is_duplicate_line" else name
    assert unreadable["callers"] == [(module, reader)]


@pytest.mark.parametrize("name,call,collection,found,lenient", CASES, ids=IDS)
def test_the_default_is_unchanged_and_still_answers_nothing_found(
        data_dir, unreadable, name, call, collection, found, lenient):
    """Pinned so nobody mistakes the default for the safe one: this is the
    fail-open answer the callers still get until each is moved to strict."""
    unreadable["collections"].add(collection)
    assert call(data_dir) == lenient
    assert lenient != found


@pytest.mark.parametrize("name,call,collection,found,lenient", CASES, ids=IDS)
def test_strict_still_answers_nothing_found_for_a_collection_that_is_not_installed(
        tmp_path, name, call, collection, found, lenient):
    """Not installed is a fact, not a fault: app-finance without closed
    periods ever having been set up has no closed periods."""
    empty = tmp_path / "nothing-installed"
    empty.mkdir()
    assert call(empty, strict=True) == lenient


def test_the_continuity_check_does_not_record_a_false_reason_under_strict(data_dir, unreadable):
    """run_gates writes its result onto the import as evidence. Lenient, an
    unreadable import history is recorded as "no prior statement for this
    account" -- which is not what happened."""
    unreadable["collections"].add("bank_statement_imports")
    lines = [{"amount_cents": "150000"}]
    balances = {"bank_account_id": "bank-1", "opening_balance_cents": "0",
                "closing_balance_cents": "150000", "base_dir": data_dir}

    lenient = object_banking.run_gates(lines, **balances)
    assert lenient["checks"]["continuity"] == {
        "ran": False, "reason": "no prior statement for this account"}
    with pytest.raises(OSError, match="unreadable"):
        object_banking.run_gates(lines, strict=True, **balances)


def test_a_corrupt_file_is_a_failure_not_an_empty_collection(data_dir):
    """The real thing rather than a patched reader: a records file whose
    header has lost its id column cannot be read."""
    path = object_records.collection_records_file("fin_closed_periods", base_dir=data_dir)
    path.write_text("start_date\tend_date\n2025-01-01\t2025-12-31\n")

    assert object_finance.closed_period_for(
        "2025-06-30", base_dir=data_dir, owner_id="ann") is None        # lenient: open
    with pytest.raises(ValueError):
        object_finance.closed_period_for(
            "2025-06-30", base_dir=data_dir, owner_id="ann", strict=True)
