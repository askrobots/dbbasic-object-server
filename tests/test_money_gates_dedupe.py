"""The four "has this already been written?" keys, declared `unique`, and
the gates around them reading strictly.

tests/test_findings_money_gates.py holds the reproductions: two
overlapping requests both passing a hook's look-before-write check, and a
gate that passed because its own read failed. This file covers what the
fix must not have broken and what it newly guarantees below the hooks:

  * the schemas declare exactly the keys the hooks and importers already
    dedupe on -- so a writer that was correct before is correct now;
  * every writer is bound, including the ones that never reach a hook;
  * the things that are NOT duplicates still land (two owners with the
    same receipt, two genuine same-day twins on one statement, a scan
    with no bytes, a setting edited in place);
  * the hooks' own messages still answer the ordinary, serial case.
"""

import contextlib
import json
import sys

import pytest

import object_banking
import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    BANK_LINE, PACKAGES, SETTING, banking_site, billing_site, build_site, failing_reads,
    fresh_handler_index, must, ok,
)


@contextlib.contextmanager
def hook_sees_nothing(collection, hook_file):
    """Put one request where an overlapping one would be: past its hook
    (whose look-before-write read finds no rows) and into the write lock.
    Only the named hook's read of the named collection is emptied; the
    write path reads the real file."""
    real = object_records.read_collection_records

    def read(name, *args, **kwargs):
        if name == collection and sys._getframe(1).f_code.co_filename.endswith(hook_file):
            return []
        return real(name, *args, **kwargs)

    object_records.read_collection_records = read
    try:
        yield
    finally:
        object_records.read_collection_records = real


def schema(package, collection):
    return json.loads((PACKAGES / package / "schemas" / f"{collection}.json").read_text())


def keys(package, collection):
    return [(rule["fields"], rule.get("scope", [])) for rule in schema(package, collection)["unique"]]


def test_each_schema_declares_the_key_its_gate_dedupes_on():
    """The constraint and the hook must be the same rule. A constraint
    wider than the hook's check would refuse writes the importers were
    right to make; a narrower one would leave the race open."""
    assert keys("app-billing", "usage_events") == [(["event_id"], ["owner_id"])]
    assert keys("app-intake", "scans") == [(["content_sha256"], ["owner_id"])]
    assert keys("app-settings", "app_settings") == [(["key"], [])]
    # object_banking.is_duplicate_line: the bank's id when there is one,
    # OR the content hash -- each per bank account.
    assert keys("app-banking", "bank_lines") == [
        (["external_id"], ["bank_account_id"]), (["line_hash"], ["bank_account_id"])]


# --- usage events --------------------------------------------------------------------


def usage(site, who, record_id, event, quantity="10"):
    return site.post("usage_events", who, {"id": record_id, "event_id": event,
                                           "metric": "api_calls", "quantity": quantity})


def test_one_event_key_is_one_event_per_owner_not_across_owners(tmp_path, monkeypatch):
    """event_id is the CALLER's idempotency key. Two customers who both
    number their requests from 1 are not retrying each other."""
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-finance",
                       "app-invoices", "app-payments", "app-billing"], users=("ann", "bob"))

    ok(usage(site, "ann", "u1", "evt-1"), "ann's event")
    ok(usage(site, "bob", "u2", "evt-1"), "bob's event with the same key")
    status, body = usage(site, "ann", "u3", "evt-1")

    assert status == 409 and body["code"] == "unique_violation", body
    assert sorted(row["id"] for row in site.rows("usage_events", event_id="evt-1")) == ["u1", "u2"]


def test_a_storage_level_writer_cannot_record_a_usage_event_twice(tmp_path, monkeypatch):
    """A metering agent or importer writing through object_records never
    reaches hook_usage_events. The key holds for it anyway."""
    site = billing_site(tmp_path, monkeypatch)
    event = {"event_id": "evt-9", "metric": "api_calls", "quantity": "10", "owner_id": "ann"}
    object_records.create_collection_record("usage_events", {"id": "u1", **event},
                                            base_dir=site.data, actor="meter")

    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        object_records.create_collection_record("usage_events", {"id": "u2", **event},
                                                base_dir=site.data, actor="meter")

    assert refusal.value.existing_id == "u1" and "billed twice" in str(refusal.value)
    assert [row["id"] for row in site.rows("usage_events")] == ["u1"]


def test_the_rollup_can_still_mark_an_event_rated(tmp_path, monkeypatch):
    """system_usage_rollup updates {"rated": "true"} on events it has
    folded. An update is checked only for a key it changes."""
    site = billing_site(tmp_path, monkeypatch)
    ok(usage(site, "ann", "u1", "evt-1"), "event")

    rated = object_records.update_collection_record(
        "usage_events", "u1", {"rated": "true"}, base_dir=site.data, actor="usage_rollup")

    assert rated["rated"] == "true"


def test_the_loser_of_an_overlap_is_told_it_was_a_duplicate(tmp_path, monkeypatch):
    """What the retrying client sees when it loses the race inside the
    lock: a 409 it can treat as "it landed", with the constraint's fields."""
    site = billing_site(tmp_path, monkeypatch)
    ok(usage(site, "ann", "u1", "evt-1"), "event")
    with hook_sees_nothing("usage_events", "hook/usage_events.py"):
        status, body = usage(site, "ann", "u2", "evt-1")

    assert status == 409 and body["code"] == "unique_violation", body
    assert body["fields"] == ["event_id"] and body["scope"] == ["owner_id"]
    assert [row["id"] for row in site.rows("usage_events")] == ["u1"]


# --- scans ---------------------------------------------------------------------------


def scan(site, who, record_id, digest):
    return site.post("scans", who, {"id": record_id, "filename": f"{record_id}.jpg",
                                    "content_sha256": digest})


def test_the_same_document_received_by_two_owners_is_two_scans(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch, ["app-views", "app-entities", "app-intake"],
                      users=("ann", "bob"))

    ok(scan(site, "ann", "s1", "aaaa"), "ann's copy")
    ok(scan(site, "bob", "s2", "aaaa"), "bob's copy of the same invoice PDF")

    assert sorted(row["id"] for row in site.rows("scans")) == ["s1", "s2"]


def test_scans_without_bytes_are_never_each_others_duplicates(tmp_path, monkeypatch):
    """Text-only intake has no content hash. A blank key is no key: it is
    exempt, as it always was in the hook."""
    site = build_site(tmp_path, monkeypatch, ["app-views", "app-entities", "app-intake"])

    for record_id in ("t1", "t2", "t3"):
        ok(site.post("scans", "ann", {"id": record_id, "filename": f"{record_id}.txt"}), record_id)

    assert len(site.rows("scans")) == 3


def test_a_storage_level_writer_cannot_store_one_document_twice(tmp_path, monkeypatch):
    """action_scan_ingest writes scans through object_records after its own
    look-before-write check -- the same shape as the hook, with the same
    gap. The key now holds underneath it."""
    site = build_site(tmp_path, monkeypatch, ["app-views", "app-entities", "app-intake"])
    row = {"filename": "receipt.jpg", "content_sha256": "cccc", "owner_id": "ann"}
    object_records.create_collection_record("scans", {"id": "s1", **row},
                                            base_dir=site.data, actor="action_scan_ingest")

    with pytest.raises(object_records.UniqueConstraintError):
        object_records.create_collection_record("scans", {"id": "s2", **row},
                                                base_dir=site.data, actor="action_scan_ingest")
    assert [r["id"] for r in site.rows("scans")] == ["s1"]


def test_the_scan_processor_can_still_move_a_scan_through_its_states(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch, ["app-views", "app-entities", "app-intake"])
    ok(scan(site, "ann", "s1", "dddd"), "scan")

    for status in ("processing", "extracted"):
        object_records.update_collection_record(
            "scans", "s1", {"status": status, "ocr_text": "TOTAL 12.50"},
            base_dir=site.data, actor="scan_processor")

    assert site.get("scans", "s1")["status"] == "extracted"


# --- bank lines ------------------------------------------------------------------------


def test_two_genuine_same_day_twins_on_one_statement_both_land(tmp_path, monkeypatch):
    """Two identical 4.50 coffees on one day are both real. The importers
    give the second an ordinal so its line_hash differs; the constraint is
    on that hash, so it does not collapse them."""
    site = banking_site(tmp_path, monkeypatch)
    twins = object_banking.assign_line_hashes([
        {"posted_on": "2026-07-03", "amount_cents": -450, "description": "COFFEE"},
        {"posted_on": "2026-07-03", "amount_cents": -450, "description": "COFFEE"}])
    must(twins[0]["line_hash"] != twins[1]["line_hash"], "the ordinal did not disambiguate")

    for index, line in enumerate(twins):
        object_records.create_collection_record(
            "bank_lines", {"id": f"b{index}", "bank_account_id": "bank-1",
                           "posted_on": line["posted_on"], "amount_cents": str(line["amount_cents"]),
                           "description": line["description"], "line_hash": line["line_hash"],
                           "owner_id": "ann"},
            base_dir=site.data, actor="action_import_bank_csv")

    assert len(site.rows("bank_lines")) == 2


def test_an_importer_working_from_stale_keys_cannot_put_a_line_on_file_twice(
        tmp_path, monkeypatch):
    """object_banking.land_lines dedupes against keys its caller read before
    writing anything. Two retries of one interrupted import each read
    those keys and then both try to write the same missing lines -- the
    case the importers' own note left open, because a read cannot close
    it. Here the second runs with the keys as they were before the first
    wrote: every one of its writes is refused inside the lock, and it
    counts them as duplicates instead of landing them."""
    site = banking_site(tmp_path, monkeypatch)
    account = site.get("value_accounts", "bank-1")
    lines = object_banking.assign_line_hashes([
        {"posted_on": "2026-07-02", "amount_cents": 150000, "description": "ACME CORP",
         "external_id": "", "raw": "07/02/2026\tACME CORP\t1500.00"},
        {"posted_on": "2026-07-05", "amount_cents": -2500, "description": "MONTHLY SERVICE FEE",
         "external_id": "", "raw": "07/05/2026\tMONTHLY SERVICE FEE\t-25.00"}])
    stale = object_banking.existing_line_keys("bank-1", base_dir=site.data, strict=True)
    must(stale == (set(), set()), f"expected an empty ledger to start from: {stale}")

    def land():
        return object_banking.land_lines(
            "", "bank-1", lines, account=account, user_id="ann", base_dir=site.data,
            actor="action_import_bank_csv", known=stale)

    assert land() == {"imported": 2, "duplicates": 0}
    assert land() == {"imported": 0, "duplicates": 2}
    assert sorted(int(row["amount_cents"]) for row in site.rows("bank_lines")) == [-2500, 150000]


def test_the_same_line_on_two_bank_accounts_is_two_lines(tmp_path, monkeypatch):
    site = banking_site(tmp_path, monkeypatch)
    ok(site.post("value_accounts", "ann", {"id": "bank-2", "name": "Savings", "kind": "bank"}),
       "second account")

    ok(site.post("bank_lines", "ann", {"id": "b1", **BANK_LINE}), "on checking")
    ok(site.post("bank_lines", "ann", {"id": "b2", **BANK_LINE, "bank_account_id": "bank-2"}),
       "the same transfer seen from savings")

    assert len(site.rows("bank_lines")) == 2


def test_a_bank_transaction_id_lands_once_even_if_the_bank_rewords_the_memo(tmp_path, monkeypatch):
    """The FITID is the stronger key: it survives the bank re-wording a
    description, which a content hash does not. Enforced below the hook,
    for the OFX importer's storage-level writes."""
    site = banking_site(tmp_path, monkeypatch)
    base = {"bank_account_id": "bank-1", "posted_on": "2026-07-02", "amount_cents": "150000",
            "external_id": "FITID-0001", "owner_id": "ann"}
    object_records.create_collection_record(
        "bank_lines", {"id": "b1", **base, "description": "ACME CORP", "line_hash": "h1"},
        base_dir=site.data, actor="action_import_ofx")

    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        object_records.create_collection_record(
            "bank_lines", {"id": "b2", **base, "description": "ACME CORPORATION PMT",
                           "line_hash": "h2"},
            base_dir=site.data, actor="action_import_ofx")

    assert refusal.value.fields == ["external_id"]
    assert [row["id"] for row in site.rows("bank_lines")] == ["b1"]


def test_reconciling_a_line_does_not_trip_its_own_keys(tmp_path, monkeypatch):
    """The matcher and resolve_bank_line update match_status, matched_to,
    suggestions on lines that hold a key. Keeping your own key is not a
    collision."""
    site = banking_site(tmp_path, monkeypatch)
    ok(site.post("bank_lines", "ann", {"id": "b1", **BANK_LINE}), "line")

    object_records.update_collection_record(
        "bank_lines", "b1", {"match_status": "suggested", "suggestions": "[]"},
        base_dir=site.data, actor="bank_matcher")
    ok(site.put("bank_lines", "b1", "ann", {"match_status": "matched",
                                            "matched_to": "payments/p1"}), "confirm the match")

    assert site.get("bank_lines", "b1")["match_status"] == "matched"


def duplicate_on_disk(site, collection, record_id, new_id):
    """A second copy of a stored row, the way a box installed before the
    constraint holds one: written straight into the file."""
    path = object_records.collection_records_file(collection, base_dir=site.data)
    header, *rows = path.read_text().rstrip("\n").split("\n")
    names = header.split("\t")
    cells = next(dict(zip(names, row.split("\t"))) for row in rows
                 if row.split("\t")[names.index("id")] == record_id)
    cells["id"] = new_id
    with path.open("a") as handle:
        handle.write("\t".join(cells[name] for name in names) + "\n")


def test_bank_lines_already_on_file_twice_are_still_read_and_reconciled(tmp_path, monkeypatch):
    """A box that took a duplicate statement line before v2 keeps both rows:
    the constraint does not pick a winner, and neither row is frozen. Each
    can still be matched -- by the matcher (storage level) and by a person
    -- because keeping your own key is not taking one. A third copy is
    refused."""
    site = banking_site(tmp_path, monkeypatch)
    ok(site.post("bank_lines", "ann", {"id": "b1", **BANK_LINE}), "line")
    duplicate_on_disk(site, "bank_lines", "b1", "b2")
    must(len(site.rows("bank_lines")) == 2, "the duplicate did not read back")

    found = object_records.find_unique_violations("bank_lines", base_dir=site.data)
    assert [sorted(entry["ids"]) for entry in found] == [["b1", "b2"]]

    object_records.update_collection_record(
        "bank_lines", "b2", {"match_status": "suggested", "suggestions": "[]"},
        base_dir=site.data, actor="bank_matcher")
    ok(site.put("bank_lines", "b1", "ann", {"match_status": "matched",
                                            "matched_to": "payments/p1"}), "match one copy")
    ok(site.put("bank_lines", "b2", "ann", {"match_status": "matched",
                                            "matched_to": "payments/p1"}), "and the other")
    assert [row["match_status"] for row in site.rows("bank_lines")] == ["matched", "matched"]

    line = {key: site.get("bank_lines", "b1")[key]
            for key in ("bank_account_id", "posted_on", "amount_cents", "description", "line_hash")}
    with pytest.raises(object_records.UniqueConstraintError):
        object_records.create_collection_record(
            "bank_lines", {"id": "b3", **line, "raw": "again", "owner_id": "ann"},
            base_dir=site.data, actor="some_importer")


def test_usage_events_already_recorded_twice_can_still_be_rated(tmp_path, monkeypatch):
    """The rollup marks events rated with a storage-level update; a pair
    that was metered twice before v2 is still read and still marked, not
    stranded unrated forever."""
    site = billing_site(tmp_path, monkeypatch)
    ok(usage(site, "ann", "u1", "evt-1"), "event")
    duplicate_on_disk(site, "usage_events", "u1", "u2")
    must(len(site.rows("usage_events", event_id="evt-1")) == 2, "the duplicate did not read back")

    for event in ("u1", "u2"):
        object_records.update_collection_record(
            "usage_events", event, {"rated": "true"}, base_dir=site.data, actor="usage_rollup")
    assert [row["rated"] for row in site.rows("usage_events")] == ["true", "true"]


def test_an_unreadable_ledger_is_no_longer_the_bank_hooks_to_answer(tmp_path, monkeypatch):
    """The hook used to read bank_lines and refuse (503) when it could not,
    because the helper answered "none on file" and the duplicate passed. It
    reads nothing now: the duplicate is `unique`'s, inside the lock, and a
    hook that cannot look cannot fail open. What still holds is the outcome
    the old test existed for: with the helper's read failing, the repeat of
    a line already on file is refused and nothing lands."""
    site = banking_site(tmp_path, monkeypatch)
    ok(site.post("bank_lines", "ann", {"id": "b0", **BANK_LINE}), "first line")

    with failing_reads("bank_lines", "object_banking.py") as fired:
        status, body = site.post("bank_lines", "ann", {"id": "b1", **BANK_LINE})

    assert fired == [], f"something still reads the ledger before the lock: {fired}"
    assert status == 409 and body.get("code") == "unique_violation", (status, body)
    assert [row["id"] for row in site.rows("bank_lines")] == ["b0"]


# --- settings --------------------------------------------------------------------------


def test_a_setting_is_still_edited_in_place_and_may_be_renamed_to_a_free_key(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch, ["app-settings"])
    ok(site.post("app_settings", "admin", {"id": "s1", **SETTING, "value": "1300"}), "first row")
    ok(site.post("app_settings", "admin", {"id": "s2", "key": "payments.overpayment_policy",
                                           "value": "reject"}), "another key")

    ok(site.put("app_settings", "s1", "admin", {"value": "1400"}), "edit the value")
    ok(site.put("app_settings", "s2", "admin", {"key": "payments.some_other_policy"}), "rename")
    status, body = site.put("app_settings", "s2", "admin", {"key": SETTING["key"]})

    assert status == 409 and body["code"] == "unique_violation", body
    assert site.get("app_settings", "s1")["value"] == "1400"
    assert site.get("app_settings", "s2")["key"] == "payments.some_other_policy"


def test_a_storage_level_writer_cannot_configure_a_key_twice(tmp_path, monkeypatch):
    """Seeds, migrations and setup scripts write app_settings through
    object_records. Readers take the first row for a key, so their second
    row would have been silently ignored too."""
    site = build_site(tmp_path, monkeypatch, ["app-settings"])
    object_records.create_collection_record(
        "app_settings", {"id": "s1", **SETTING, "value": "1300"}, base_dir=site.data, actor="setup")

    with pytest.raises(object_records.UniqueConstraintError) as refusal:
        object_records.create_collection_record(
            "app_settings", {"id": "s2", **SETTING, "value": "1400"},
            base_dir=site.data, actor="setup")

    assert "already configured" in str(refusal.value) and refusal.value.existing_id == "s1"


def test_duplicate_keys_already_on_a_box_are_reported_not_broken(tmp_path, monkeypatch):
    """An installed box may already hold two rows for one key (that is the
    incident). Declaring the constraint over them does not fail and does
    not remove either; find_unique_violations is how they are found. The
    way out is the one the hook has always pointed at -- it refuses an
    edit to either row while the other holds the key -- so the operator
    DELETES the stale one, and that must still work. The survivor is then
    an ordinary setting again."""
    site = build_site(tmp_path, monkeypatch, ["app-settings"])
    ok(site.post("app_settings", "admin", {"id": "old", **SETTING, "value": "1300"}), "first row")
    # The second row arrives the way it did on the live box: before
    # anything refused it. Written straight into the file.
    path = object_records.collection_records_file("app_settings", base_dir=site.data)
    header, first = path.read_text().rstrip("\n").split("\n")
    cells = dict(zip(header.split("\t"), first.split("\t")))
    cells.update({"id": "new", "value": "1400"})
    path.write_text("\n".join([header, first, "\t".join(cells[name] for name in header.split("\t"))]) + "\n")
    must(len(site.rows("app_settings", key=SETTING["key"])) == 2, "the duplicate did not read back")

    found = object_records.find_unique_violations("app_settings", base_dir=site.data)
    assert [sorted(entry["ids"]) for entry in found] == [["new", "old"]]

    # `unique` judges only a key an update CHANGES: editing the value of
    # either duplicate is allowed (the hook used to refuse it, as a side
    # effect of looking the key up), renaming one onto the key is not.
    ok(site.put("app_settings", "new", "admin", {"value": "1450"}), "edit a duplicate")
    ok(site.put("app_settings", "new", "admin", {"value": "1400"}), "and back")

    ok(site.delete("app_settings", "old", "admin"), "delete the stale one")
    assert object_records.find_unique_violations("app_settings", base_dir=site.data) == []
    ok(site.put("app_settings", "new", "admin", {"value": "1500"}), "the survivor is editable")
    assert [(row["id"], row["value"]) for row in site.rows("app_settings")] == [("new", "1500")]
