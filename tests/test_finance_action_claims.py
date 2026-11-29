"""Finance and inventory actions that claim before they write.

Companion to tests/test_findings_actions.py, whose strict-xfail findings
these fixes turned green. Those reproduce each bug in one deterministic
interleaving; the tests here pin the fix from the other sides -- a real
race between threads (AGENTS.md: "verify by reproduction"), a retry after
a crash at each step, and the refusals a fix adds.

Races are forced, not hoped for: each racing thread waits on a barrier at
a point AFTER it has read the state it decides on and BEFORE it writes,
so every thread has made its decision before any of them writes. If the
code serialised them anyway (a lock taken earlier), the barrier times
out and the threads proceed one at a time -- the test still passes for
the right reason, it just stops proving the overlap. Nothing here touches
the network.
"""

import pathlib
import threading

import pytest

import object_execution
import object_intake
import object_records
import python_object_runtime

import test_document_intake as tdi
import test_period_locking as tpl

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
RUNTIME = python_object_runtime.PythonObjectRuntime()


def execute(root, object_id, payload, method="POST"):
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            object_id, method=method, payload=payload),
        roots=[root])


def race(n, target, gate_module, gate_name):
    """Run target(i) in n threads; each blocks inside gate_module.gate_name
    until all n have reached it. Returns the results in thread order."""
    barrier = threading.Barrier(n, timeout=5)
    real = getattr(gate_module, gate_name)
    passed = threading.local()

    def gated(*args, **kwargs):
        if not getattr(passed, "done", False):
            passed.done = True
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        return real(*args, **kwargs)

    results = [None] * n
    errors = []

    def worker(i):
        try:
            results[i] = target(i)
        except BaseException as exc:            # pragma: no cover - reported
            errors.append(exc)

    setattr(gate_module, gate_name, gated)
    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        setattr(gate_module, gate_name, real)
    assert not errors, errors
    return results


# =============================================================================
# confirm_scan: one scan, one expense
# =============================================================================

def extracted_scan(tmp_path, monkeypatch):
    data_dir = tdi.setup_env(tmp_path, monkeypatch)
    scan_id = tdi.ingest()["scan_id"]
    tdi.run("system_scan_processor")
    assert tdi.scan(data_dir, scan_id)["status"] == "extracted"
    return data_dir, scan_id


def test_racing_confirmations_of_one_scan_book_one_expense(tmp_path, monkeypatch):
    """Four clicks land together. Every one of them has read the scan as
    unconfirmed (the barrier sits after that read) before any writes; the
    unique key on expenses.generated_from lets exactly one expense in, and
    every answer names that one."""
    data_dir, scan_id = extracted_scan(tmp_path, monkeypatch)

    results = race(4, lambda i: tdi.confirm({"scan_id": scan_id}),
                   object_intake, "normalize_extraction")

    rows = tdi.expenses(data_dir)
    assert len(rows) == 1, f"{len(rows)} expenses for one scan"
    assert all(r and r.get("ok") for r in results), results
    assert {r["expense_id"] for r in results} == {rows[0]["id"]}
    assert rows[0]["generated_from"] == f"scans/{scan_id}"
    assert tdi.scan(data_dir, scan_id)["confirmed_record"] == f"expenses/{rows[0]['id']}"


def test_a_confirmation_that_failed_after_the_expense_links_it_on_retry(
        tmp_path, monkeypatch):
    """The expense was written and the scan stamp then failed (a crash, a
    full disk). The retry must not book a second expense; it links the
    first and finishes the job."""
    data_dir, scan_id = extracted_scan(tmp_path, monkeypatch)
    real = object_records.update_collection_record

    def failing(collection, *a, **k):
        if collection == "scans":
            raise OSError("disk full while stamping the scan")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "update_collection_record", failing)
    first = tdi.confirm({"scan_id": scan_id})
    monkeypatch.setattr(object_records, "update_collection_record", real)
    assert first["status"] == 409 and "disk full" in first["error"]
    assert len(tdi.expenses(data_dir)) == 1

    retry = tdi.confirm({"scan_id": scan_id})
    rows = tdi.expenses(data_dir)
    assert len(rows) == 1
    assert retry["ok"] and retry["duplicate"] is True
    assert retry["expense_id"] == first["expense_id"] == rows[0]["id"]
    assert tdi.scan(data_dir, scan_id)["status"] == "confirmed"


def test_an_unread_scan_is_refused_before_anything_is_written(
        tmp_path, monkeypatch):
    data_dir = tdi.setup_env(tmp_path, monkeypatch)
    scan_id = tdi.ingest()["scan_id"]            # not processed: pending
    result = tdi.confirm({"scan_id": scan_id, "amount_cents": "899"})
    assert result["status"] == 409
    assert "cannot move from 'pending' to 'confirmed'" in result["error"]
    assert tdi.expenses(data_dir) == []


def test_no_client_write_can_set_an_expense_generated_from(tmp_path, monkeypatch):
    """The key is read_only: an ordinary write cannot plant scans/{id} on a
    hand-made expense and so block that scan's real confirmation."""
    data_dir = tdi.setup_env(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        object_records.create_collection_record(
            "expenses",
            {"id": "e-squat", "description": "x", "incurred_on": "2026-06-15",
             "amount_cents": "1", "generated_from": "scans/abc"},
            base_dir=data_dir)


# =============================================================================
# reverse_journal: the period lock
# =============================================================================

FINANCE_OBJECTS = PACKAGES / "app-finance" / "objects"
DAN = {"user_id": "dan", "roles": []}


def q1_journal(tmp_path, monkeypatch):
    import test_findings_actions as tfa
    data_dir = tpl.setup_env(tmp_path, monkeypatch)
    tfa.posted_journal_in_q1(data_dir)
    return data_dir


def mirrors(data_dir):
    return [j for j in object_records.read_collection_records(
        "fin_journals", base_dir=data_dir)
        if j.get("generated_from") == "reversal:j-q1"]


def test_a_reversal_of_a_closed_period_journal_names_the_period(
        tmp_path, monkeypatch):
    data_dir = q1_journal(tmp_path, monkeypatch)
    result = execute(FINANCE_OBJECTS, "action_reverse_journal",
                     {"journal_id": "j-q1", "_identity": DAN}).result
    assert result["status"] == 409
    assert "2026-01-01 to 2026-03-31" in result["error"]
    assert mirrors(data_dir) == []


def test_a_reversal_dated_in_an_open_period_posts_there(tmp_path, monkeypatch):
    data_dir = q1_journal(tmp_path, monkeypatch)
    result = execute(FINANCE_OBJECTS, "action_reverse_journal",
                     {"journal_id": "j-q1", "date": "2026-04-01",
                      "_identity": DAN}).result
    assert result["status"] == 200 and result["posted"] is True, result
    [mirror] = mirrors(data_dir)
    assert mirror["date"] == "2026-04-01" and mirror["status"] == "posted"


def test_a_reversal_cannot_be_dated_into_a_closed_period_either(
        tmp_path, monkeypatch):
    data_dir = q1_journal(tmp_path, monkeypatch)
    result = execute(FINANCE_OBJECTS, "action_reverse_journal",
                     {"journal_id": "j-q1", "date": "2026-03-31",
                      "_identity": DAN}).result
    assert result["status"] == 409 and mirrors(data_dir) == []
    bad = execute(FINANCE_OBJECTS, "action_reverse_journal",
                  {"journal_id": "j-q1", "date": "next tuesday",
                   "_identity": DAN}).result
    assert bad["status"] == 400 and mirrors(data_dir) == []


def test_unreadable_closed_periods_refuse_the_reversal(tmp_path, monkeypatch):
    """An unreadable lock is not an open one."""
    data_dir = q1_journal(tmp_path, monkeypatch)
    real = object_records.read_collection_records

    def failing(collection, *a, **k):
        if collection == "fin_closed_periods":
            raise OSError("closed periods unreadable")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "read_collection_records", failing)
    result = execute(FINANCE_OBJECTS, "action_reverse_journal",
                     {"journal_id": "j-q1", "date": "2026-04-01",
                      "_identity": DAN}).result
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert result["status"] == 409 and "closed periods" in result["error"]
    assert mirrors(data_dir) == []


# =============================================================================
# record_count: the evidence before the journal
# =============================================================================

import test_cash_counts as tcc   # noqa: E402


def till_balance(data_dir):
    return sum(int(l["debit_cents"]) - int(l["credit_cents"])
               for l in object_records.read_collection_records(
                   "fin_journal_lines", base_dir=data_dir)
               if l["account_id"] == tcc.CASH
               and l["journal_id"] in {j["id"] for j in object_records.read_collection_records(
                   "fin_journals", base_dir=data_dir) if j["status"] == "posted"})


def test_a_count_whose_journal_fails_keeps_the_count_and_says_nothing_was_booked(
        tmp_path, monkeypatch):
    import object_finance
    data_dir = tcc.setup_env(tmp_path, monkeypatch)
    tcc.make_till(data_dir)
    tcc.book_cash(data_dir, 20000)

    def broken(*a, **k):
        raise OSError("ledger write failed")

    real = object_finance.compose_posted_journal
    monkeypatch.setattr(object_finance, "compose_posted_journal", broken)
    result = tcc.count({"value_account_id": tcc.TILL, "counted_minor": 19750,
                        "counted_on": "2026-07-31"})
    monkeypatch.setattr(object_finance, "compose_posted_journal", real)
    assert result["status"] == 500 and "NOT booked" in result["error"]
    [row] = tcc.counts(data_dir)
    assert row["variance_minor"] == "-250" and row["journal_id"] == ""
    assert till_balance(data_dir) == 20000

    # The books still say 20000, so the next count books the shortage once.
    again = tcc.count({"value_account_id": tcc.TILL, "counted_minor": 19750,
                       "counted_on": "2026-07-31"})
    assert again["status"] == 200 and again["journal"]["posted"] is True
    assert till_balance(data_dir) == 19750


def test_racing_counts_of_one_till_book_the_shortage_once(tmp_path, monkeypatch):
    """A double click, or two people at one drawer: both counts read the
    same 20000 book balance before either writes (the barrier sits at the
    first write). Found while fixing the orphan journal: the books lost
    500 for a 250 shortage. Now one count books it and the other is
    refused against the same books."""
    data_dir = tcc.setup_env(tmp_path, monkeypatch)
    tcc.make_till(data_dir)
    tcc.book_cash(data_dir, 20000)

    results = race(3, lambda i: tcc.count({"value_account_id": tcc.TILL,
                                           "counted_minor": 19750,
                                           "counted_on": "2026-07-31"}),
                   object_records, "create_collection_record")

    assert till_balance(data_dir) == 19750, results
    assert sorted(r["status"] for r in results) == [200, 409, 409], results
    booked = [c for c in tcc.counts(data_dir) if c["journal_id"]]
    assert len(booked) == 1 and len(tcc.counts(data_dir)) == 1

    # The books moved, so a later recount is an ordinary count again.
    later = tcc.count({"value_account_id": tcc.TILL, "counted_minor": 19750,
                       "counted_on": "2026-07-31"})
    assert later["status"] == 200 and later["variance_minor"] == 0


def test_a_count_whose_link_fails_still_names_the_count_from_the_journal(
        tmp_path, monkeypatch):
    data_dir = tcc.setup_env(tmp_path, monkeypatch)
    tcc.make_till(data_dir)
    tcc.book_cash(data_dir, 20000)
    real = object_records.update_collection_record

    def failing(collection, *a, **k):
        if collection == "value_account_counts":
            raise OSError("disk full while linking")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "update_collection_record", failing)
    result = tcc.count({"value_account_id": tcc.TILL, "counted_minor": 19750,
                        "counted_on": "2026-07-31"})
    monkeypatch.setattr(object_records, "update_collection_record", real)
    assert result["status"] == 200 and "linking it to the count failed" in result["warning"]
    [row] = tcc.counts(data_dir)
    journal = object_records.get_collection_record(
        "fin_journals", result["journal"]["journal_id"], base_dir=data_dir)
    assert journal["generated_from"] == f"value_account_counts/{row['id']}"


# =============================================================================
# generate_tm_invoice: claimed numbers, claimed hours
# =============================================================================

import test_tm_billing as ttm   # noqa: E402


def approved_hours(data_dir, *ids, project="proj-acme"):
    for log_id in ids:
        ttm.log_time(data_dir, log_id, status="submitted", project_id=project)
        assert ttm.approve(data_dir, log_id)["ok"]


def test_racing_invoice_runs_bill_each_hour_once(tmp_path, monkeypatch):
    """Four runs start together, every one after reading the same three
    approved hours as unbilled (the barrier sits at the first write). The
    hours are billed once in total, every invoice that exists has lines and
    a total, and no two invoices share a number."""
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    approved_hours(data_dir, "t1", "t2", "t3")

    results = race(4, lambda i: ttm.generate({"project_id": "proj-acme",
                                              "through_date": "2026-06-30"}),
                   object_records, "create_collection_record")

    invoices = ttm.invoices(data_dir)
    billed = sum(int(i["total_cents"]) for i in invoices)
    assert billed == 3 * 15000, (billed, results)
    assert sum(r["entries_billed"] for r in results if r.get("invoiced")) == 3
    assert all(int(i["total_cents"]) > 0 for i in invoices), invoices
    numbers = [i["number"] for i in invoices]
    assert len(numbers) == len(set(numbers)), numbers
    per_invoice = {}
    for log_id in ("t1", "t2", "t3"):
        row = ttm.entry(data_dir, log_id)
        assert row["status"] == "billed"
        per_invoice[row["invoice_id"]] = per_invoice.get(row["invoice_id"], 0) + 1
    lines = ttm.lines(data_dir)
    for invoice in invoices:
        on_it = [l for l in lines if l["invoice_id"] == invoice["id"]]
        assert sum(int(l["line_total_cents"]) for l in on_it) == int(invoice["total_cents"])
        assert per_invoice.get(invoice["id"], 0) * 15000 == int(invoice["total_cents"])


def test_projects_sharing_a_prefix_get_different_numbers(tmp_path, monkeypatch):
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    object_records.create_collection_record(
        "projects", {"id": "proj-acme-2", "name": "Acme Two", "owner_id": "boss"},
        base_dir=data_dir)
    approved_hours(data_dir, "t1")
    approved_hours(data_dir, "t2", project="proj-acme-2")
    ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    ttm.generate({"project_id": "proj-acme-2", "through_date": "2026-06-30"})
    numbers = sorted(i["number"] for i in ttm.invoices(data_dir))
    assert numbers == ["TM-proj-acm-2026-06-30", "TM-proj-acm-2026-06-30-2"]


def test_a_number_already_typed_on_an_invoice_is_not_reissued(tmp_path, monkeypatch):
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    object_records.create_collection_record(
        "invoices", {"id": "inv-typed", "number": "TM-proj-acm-2026-06-30",
                     "customer_name": "x", "status": "draft", "owner_id": "boss"},
        base_dir=data_dir)
    approved_hours(data_dir, "t1")
    result = ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    assert result["number"] == "TM-proj-acm-2026-06-30-2"


def test_a_run_that_loses_every_entry_leaves_no_empty_invoice(tmp_path, monkeypatch):
    """An edit lands between the read and the claim, so the compare fails:
    nothing is billed, the empty header is deleted (releasing its number),
    and the next run bills the hour under the first number."""
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    approved_hours(data_dir, "t1")
    real = object_records.update_collection_record

    def someone_else_first(collection, record_id, patch, **kwargs):
        if collection == "time_logs" and kwargs.get("expected_rev"):
            real(collection, record_id, {"notes": "edited meanwhile"},
                 base_dir=kwargs["base_dir"])
        return real(collection, record_id, patch, **kwargs)

    monkeypatch.setattr(object_records, "update_collection_record", someone_else_first)
    result = ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    monkeypatch.setattr(object_records, "update_collection_record", real)
    assert result["invoiced"] == 0
    assert ttm.invoices(data_dir) == []
    assert ttm.entry(data_dir, "t1")["status"] == "approved"
    again = ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    assert again["invoiced"] == 1 and again["number"] == "TM-proj-acm-2026-06-30"


# =============================================================================
# bank statement imports: resume, refuse, converge
# =============================================================================

import test_bank_import as tbi        # noqa: E402
import test_bank_import_ofx as tbo    # noqa: E402


def bank_rows(data_dir, collection):
    return object_records.read_collection_records(collection, base_dir=data_dir)


def test_a_resumed_import_puts_every_line_under_the_original_import(
        tmp_path, monkeypatch):
    import test_findings_actions as tfa
    data_dir = tbi.setup_env(tmp_path, monkeypatch)
    restore = tfa.fail_nth_write(monkeypatch, "bank_lines", 2)
    crashed = execute(tbi.BANKING_OBJECTS, "action_import_bank_csv", {
        "_identity": {"user_id": "dan"}, "bank_account_id": tbi.ACCOUNT,
        "profile_id": tbi.PROFILE, "content": tbi.STATEMENT,
        "opening_balance_cents": 0, "closing_balance_cents": 133265})
    restore()
    assert not crashed.ok
    [import_row] = bank_rows(data_dir, "bank_statement_imports")

    retry = tbi.import_statement()
    assert retry["already_imported"] and retry["resumed"] and retry["imported"] == 2
    assert retry["import_id"] == import_row["id"]
    assert {l["import_id"] for l in bank_rows(data_dir, "bank_lines")} == {import_row["id"]}
    assert len(bank_rows(data_dir, "bank_statement_imports")) == 1

    again = tbi.import_statement()                 # now complete: a no-op
    assert again["already_imported"] and again["imported"] == 0
    assert "resumed" not in again
    assert len(bank_rows(data_dir, "bank_lines")) == 3


@pytest.mark.parametrize("collection", ["bank_statement_imports", "bank_lines"])
def test_an_unreadable_history_refuses_the_import_and_writes_nothing(
        tmp_path, monkeypatch, collection):
    """The gate reads are strict now: an unreadable history is a 409, not
    "never imported" / "no lines on file" (which put lines on file twice)."""
    data_dir = tbi.setup_env(tmp_path, monkeypatch)
    real = object_records.read_collection_records

    def failing(name, *a, **k):
        if name == collection:
            raise OSError(f"{name} unreadable")
        return real(name, *a, **k)

    monkeypatch.setattr(object_records, "read_collection_records", failing)
    outcome = execute(tbi.BANKING_OBJECTS, "action_import_bank_csv", {
        "_identity": {"user_id": "dan"}, "bank_account_id": tbi.ACCOUNT,
        "profile_id": tbi.PROFILE, "content": tbi.STATEMENT,
        "opening_balance_cents": 0, "closing_balance_cents": 133265})
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert outcome.ok and outcome.result["status"] == 409, outcome.result
    assert f"{collection} unreadable" in outcome.result["error"]
    assert bank_rows(data_dir, "bank_statement_imports") == []
    assert bank_rows(data_dir, "bank_lines") == []
    assert tbi.import_statement()["imported"] == 3     # readable again: normal


def test_racing_imports_of_one_file_land_one_import_and_no_doubled_lines(
        tmp_path, monkeypatch):
    """Three uploads of the same OFX file at once, every one past the
    "already imported?" read before any writes. The derived import id lets
    one import row in; the others are told it is already being imported."""
    data_dir = tbo.setup_env(tmp_path, monkeypatch)
    results = race(3, lambda i: tbo.run({"bank_account_id": tbo.ACCOUNT,
                                         "content": tbo.JULY}),
                   object_records, "create_collection_record")
    assert len(bank_rows(data_dir, "bank_statement_imports")) == 1
    assert len(bank_rows(data_dir, "bank_lines")) == 2
    assert sum(r.get("imported", 0) for r in results) == 2
    assert sum(1 for r in results if r.get("already_imported")) == 2


# =============================================================================
# apply_count: one adjustment per stock state
# =============================================================================

def test_racing_counts_of_one_shelf_adjust_the_stock_once(tmp_path, monkeypatch):
    """apply_count, the inventory twin: a shelf booked at 10 and counted at
    7, submitted three times at once. Before the fix it ended at 4 with the
    shrinkage booked twice; now one adjustment lands and the others are
    refused against the same stock."""
    import object_stock
    import test_inventory_adjustments as tia
    data_dir = tia.setup_env(tmp_path, monkeypatch)
    tia.make_product(data_dir, cost="250")
    tia.make_location(data_dir)
    tia.make_move(data_dir, "mv-in", reason="purchase", qty="10", to_loc="loc1")

    results = race(3, lambda i: tia.apply_count({"product_id": "prod1",
                                                 "location_id": "loc1",
                                                 "counted_qty": "7"}),
                   object_records, "create_collection_record")

    assert object_stock.quantity_at_location("prod1", "loc1", base_dir=data_dir) == 7
    assert sorted(r["status"] for r in results) == [200, 409, 409], results
    journals = object_records.read_collection_records("fin_journals", base_dir=data_dir)
    assert len(journals) == 1, journals
    again = tia.apply_count({"product_id": "prod1", "location_id": "loc1",
                             "counted_qty": "6"})
    assert again["status"] == 200 and again["variance"] == "-1"


# =============================================================================
# compose_posted_journal: one journal per provenance marker
# =============================================================================

def test_racing_reversals_of_one_journal_post_one_mirror(tmp_path, monkeypatch):
    """Four clicks on Reverse, every one past the "already reversed?" read
    before any writes (the barrier sits at the first write). Before the
    unique key, all four mirrors posted and the books reversed a 500 sale
    four times. Now one lands; the others are told it is already reversed."""
    import object_finance
    data_dir = q1_journal(tmp_path, monkeypatch)

    results = race(4, lambda i: execute(
        FINANCE_OBJECTS, "action_reverse_journal",
        {"journal_id": "j-q1", "date": "2026-04-01", "_identity": DAN}).result,
        object_records, "create_collection_record")

    [mirror] = mirrors(data_dir)
    assert mirror["status"] == "posted"
    assert sorted(r["status"] for r in results) == [200, 409, 409, 409], results
    assert object_finance.journal_totals(mirror["id"], base_dir=data_dir)[
        "total_debits_cents"] == 500
    stray = [l for l in object_records.read_collection_records(
                 "fin_journal_lines", base_dir=data_dir)
             if l["journal_id"] not in {"j-q1", mirror["id"]}]
    assert stray == [], "a losing reversal left lines behind"


def test_a_journal_already_composed_under_a_marker_is_answered_not_repeated(
        tmp_path, monkeypatch):
    """The storage-level answer, for every caller of compose_posted_journal
    (payments, refunds, stock losses, wallet books, recurring journals):
    a write that loses the marker to another is "already composed", with
    the journal that holds it, and writes no lines."""
    import object_finance
    data_dir = tpl.setup_env(tmp_path, monkeypatch)
    spec = dict(generated_from="payments/p-1", date="2026-05-01",
                description="Payment", owner_id="dan",
                lines=[{"account_id": "acct-cash", "debit_cents": 700},
                       {"account_id": "acct-cash", "credit_cents": 700}])
    # The second call is made as if its provenance scan had found nothing,
    # which is exactly what a call that overlapped the first one saw.
    first = object_finance.compose_posted_journal(data_dir, **spec)
    monkeypatch.setattr(object_finance, "_scan_provenance", lambda *a, **k: None)
    second = object_finance.compose_posted_journal(data_dir, **spec)

    assert first["posted"] is True
    assert second["ok"] is True and second["journal_id"] == first["journal_id"]
    assert "already composed" in second["skipped"]
    assert len(object_records.read_collection_records(
        "fin_journals", base_dir=data_dir)) == 1
    assert len(object_records.read_collection_records(
        "fin_journal_lines", base_dir=data_dir)) == 2
