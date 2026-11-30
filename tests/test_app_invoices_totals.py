"""Behavior tests for packages/app-invoices: the invoice_totals HANDLES
handler (integer-cents arithmetic, half-up tax per rate group, idempotence,
delete handling) and the guarded status transitions on invoices.status.

Structural/manifest/permission tests live in tests/test_app_invoices_package.py.
"""

import os
from pathlib import Path

import pytest

import object_execution
import object_packages
import object_permissions
import object_record_changes
import object_records
import object_schemas
import python_object_runtime

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"


@pytest.fixture(autouse=True)
def _objects_dir_is_restored():
    """_install points DBBASIC_OBJECTS_DIR at this test's object root; put
    back whatever was there before, after the test."""
    saved = os.environ.get("DBBASIC_OBJECTS_DIR")
    yield
    if saved is None:
        os.environ.pop("DBBASIC_OBJECTS_DIR", None)
    else:
        os.environ["DBBASIC_OBJECTS_DIR"] = saved


def _install(tmp_path):
    """Install app-invoices (+ app-contacts, for the customer_id relation
    target) into an isolated data dir/object root and return
    (data_dir, object_root, runtime).
    """
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()
    # conftest's isolated_default_data_dir fixture already points
    # DBBASIC_DATA_DIR at tmp_path / "data" for this test process; keep
    # them in sync so invoice_totals.py's own env-based _data_dir()
    # resolves to the same directory this test writes into.
    os.environ["DBBASIC_DATA_DIR"] = str(data_dir)
    # invoice_lines declares a locked check (settled_line) whose object
    # lives in this package: a line write must be able to find it, and a
    # declared check that is not installed refuses the write (fails closed).
    os.environ["DBBASIC_OBJECTS_DIR"] = str(object_root)

    object_packages.install_package(
        "app-invoices", root=PACKAGES_ROOT, base_dir=data_dir, object_roots=[object_root]
    )
    runtime = python_object_runtime.PythonObjectRuntime(base_dir=data_dir)
    return data_dir, object_root, runtime


def _fire(runtime, object_root, record_id, action):
    return object_execution.execute_object(
        runtime,
        object_execution.ObjectExecutionRequest(
            "system_invoice_totals",
            method="EVENT",
            payload={
                "event": f"invoice_lines.record.{action}",
                "collection": "invoice_lines",
                "record_id": record_id,
                "action": action,
            },
        ),
        roots=[object_root],
    )


def _add_payments_substrate(data_dir, paid_cents=None):
    """invoices v2 derives amount_paid/balance_due from the payments/refunds
    collections (app-payments). Give the env those schemas + collections, and
    optionally one real received payment -- the thing the old test faked by
    writing amount_paid_cents directly ("simulating a future partial-payment
    write"; the future arrived)."""
    import pathlib, shutil
    packages = pathlib.Path(__file__).resolve().parents[1] / "packages"
    schema_dir = data_dir / "schemas"
    from conftest import _stage_locked_check_objects
    for name in ("payments", "refunds"):
        shutil.copy(packages / "app-payments" / "schemas" / f"{name}.json",
                    schema_dir / f"{name}.json")
        # The schemas declare locked checks (the ledger ceilings); a write
        # to a collection whose check object is missing is refused.
        _stage_locked_check_objects(data_dir, "app-payments", name)
    for coll, hdr in (
        ("payments", "id\tinvoice_id\tamount_cents\tmethod\treceived_on\treference\tnotes\tstatus\trefunded_cents\towner_id\tcreated_at\n"),
        ("refunds", "id\tpayment_id\tinvoice_id\tamount_cents\treason\trefunded_on\towner_id\tcreated_at\n"),
    ):
        d = data_dir / "collections" / coll
        d.mkdir(parents=True, exist_ok=True)
        (d / "records.tsv").write_text(hdr)
    if paid_cents is not None:
        object_records.create_collection_record(
            "payments",
            {"id": "pay_1", "invoice_id": "inv_1", "amount_cents": str(paid_cents),
             "method": "transfer", "received_on": "2026-07-24", "owner_id": "u1"},
            base_dir=data_dir)


def _make_invoice(data_dir, **overrides):
    record = {
        "id": "inv_1",
        "number": "INV-0001",
        "customer_name": "Example Consulting LLC",
        "owner_id": "u1",
    }
    record.update(overrides)
    return object_records.create_collection_record("invoices", record, base_dir=data_dir, actor="test")


def _make_line(data_dir, **overrides):
    record = {
        "invoice_id": "inv_1",
        "description": "Line item",
        "quantity": "1",
        "unit_price_cents": "100",
        "owner_id": "u1",
    }
    record.update(overrides)
    return object_records.create_collection_record("invoice_lines", record, base_dir=data_dir, actor="test")


def test_line_total_is_quantity_times_unit_price_floored(tmp_path):
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="3", unit_price_cents="1999")

    result = _fire(runtime, object_root, "il_1", "created")
    assert result.ok is True

    line = object_records.get_collection_record("invoice_lines", "il_1", base_dir=data_dir)
    assert line["line_total_cents"] == "5997"  # 3 * 1999


def test_line_tax_uses_basis_points_rounded_half_up(tmp_path):
    """8.25% (825 bps) of 5997 cents is 494.7525 cents -- 495, half-up.
    It floored to 494 under 20-invoice-spec.md's 'floor not round', while
    the cart rounded the same line half-up, so one sale's line tax had two
    values (finding M18). Decision 2 (owner, 2026-11-30): tax is rounded
    half-up, once per rate group.
    """
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="3", unit_price_cents="1999", tax_rate_bps="825")

    _fire(runtime, object_root, "il_1", "created")

    line = object_records.get_collection_record("invoice_lines", "il_1", base_dir=data_dir)
    assert line["line_total_cents"] == "5997"
    assert line["line_tax_cents"] == "495"


def test_multi_line_invoice_totals_match_hand_computed_cents(tmp_path):
    """The worked example this package's report cites:

    Line 1: qty 3, unit_price_cents 1999, tax_rate_bps 825
        line_total = 3 * 1999 = 5997
        line_tax   = half-up(5997 * 825 / 10000) = 495  (494.7525)
    Line 2: qty 1, unit_price_cents 5000, tax_rate_bps 0
        line_total = 5000
        line_tax   = 0
    subtotal_cents    = 5997 + 5000 = 10997
    tax_cents         = 495 + 0     = 495
    total_cents       = 10997 + 495 = 11492
    amount_paid_cents = 2000 (a real received payment record now --
                              rollup/formula territory, app-payments)
    balance_due_cents = 11492 - 2000 = 9492
    """
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _add_payments_substrate(data_dir)
    _make_line(data_dir, id="il_1", description="Consulting hours",
               quantity="3", unit_price_cents="1999", tax_rate_bps="825")
    _make_line(data_dir, id="il_2", description="Software license",
               quantity="1", unit_price_cents="5000", tax_rate_bps="0")

    _fire(runtime, object_root, "il_1", "created")
    _fire(runtime, object_root, "il_2", "created")
    # Paid once the invoice says what it is worth: every writer's payment is
    # checked against its invoice (the ledger's locked check), and an
    # invoice with no lines and no total is worth nothing yet.
    object_records.create_collection_record(
        "payments",
        {"id": "pay_1", "invoice_id": "inv_1", "amount_cents": "2000",
         "method": "transfer", "received_on": "2026-07-24", "owner_id": "u1"},
        base_dir=data_dir)

    invoice = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert invoice["subtotal_cents"] == "10997"
    assert invoice["tax_cents"] == "495"
    assert invoice["total_cents"] == "11492"
    assert invoice["balance_due_cents"] == "9492"


def test_fractional_quantity_uses_decimal_not_float(tmp_path):
    """2.5 hours at 10000 cents/hr must floor to exactly 25000 cents --
    Decimal arithmetic, never a bare float multiplication that could
    introduce binary rounding error.
    """
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="2.5", unit_price_cents="10000")

    _fire(runtime, object_root, "il_1", "created")

    line = object_records.get_collection_record("invoice_lines", "il_1", base_dir=data_dir)
    assert line["line_total_cents"] == "25000"


def test_recompute_is_idempotent_and_skips_a_no_op_write(tmp_path):
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="3", unit_price_cents="1999", tax_rate_bps="825")

    first = _fire(runtime, object_root, "il_1", "created")
    assert first.result["changed"] is True

    changes_before = object_record_changes.list_record_changes(
        "invoices", record_id="inv_1", base_dir=data_dir
    )["total"]

    second = _fire(runtime, object_root, "il_1", "updated")
    assert second.result["changed"] is False

    changes_after = object_record_changes.list_record_changes(
        "invoices", record_id="inv_1", base_dir=data_dir
    )["total"]
    assert changes_after == changes_before  # no redundant write/record_change


def test_deleting_a_line_recovers_invoice_id_from_record_changes_and_resums(tmp_path):
    """The deleted line is already gone by the time this handler's
    post-commit dispatch fires -- it must recover invoice_id from the
    record_changes log's own 'before' snapshot, not the (now 404) live
    record.
    """
    data_dir, object_root, runtime = _install(tmp_path)
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="3", unit_price_cents="1999", tax_rate_bps="825")
    _make_line(data_dir, id="il_2", quantity="1", unit_price_cents="5000")
    _fire(runtime, object_root, "il_1", "created")
    _fire(runtime, object_root, "il_2", "created")

    invoice = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert invoice["total_cents"] == "11492"

    object_records.delete_collection_record("invoice_lines", "il_2", base_dir=data_dir, actor="test")
    result = _fire(runtime, object_root, "il_2", "delete")
    assert result.ok is True
    assert result.result["invoice_id"] == "inv_1"

    invoice_after = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert invoice_after["subtotal_cents"] == "5997"
    assert invoice_after["tax_cents"] == "495"
    assert invoice_after["total_cents"] == "6492"


def test_deleting_a_line_with_the_real_dispatcher_verb_resums_the_invoice(tmp_path):
    """object_server's dispatcher passes the RAW change verb ("create" /
    "update" / "delete") in request["action"] -- only request["event"] uses
    the past-participle form (see object_change_dispatch's payload-parity
    note). The handler once compared against "deleted", so a real delete
    fell through to the live-record lookup, found nothing, and silently
    skipped the recompute.
    """
    data_dir, object_root, runtime = _install(tmp_path)
    _add_payments_substrate(data_dir)  # balance_due derives via payments now
    _make_invoice(data_dir)
    _make_line(data_dir, id="il_1", quantity="3", unit_price_cents="1999", tax_rate_bps="825")
    _make_line(data_dir, id="il_2", quantity="1", unit_price_cents="5000")
    _fire(runtime, object_root, "il_1", "create")
    _fire(runtime, object_root, "il_2", "create")

    before = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert before["total_cents"] == "11492"

    object_records.delete_collection_record("invoice_lines", "il_2", base_dir=data_dir, actor="test")
    result = _fire(runtime, object_root, "il_2", "delete")
    assert result.ok is True
    assert result.result["invoice_id"] == "inv_1"

    after = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert after["subtotal_cents"] == "5997"
    assert after["total_cents"] == "6492"


def test_zero_lines_leaves_invoice_at_zero_totals(tmp_path):
    data_dir, object_root, runtime = _install(tmp_path)
    _add_payments_substrate(data_dir)  # balance_due derives via payments now
    _make_invoice(data_dir)

    invoice = object_records.get_collection_record("invoices", "inv_1", base_dir=data_dir)
    assert invoice["subtotal_cents"] == "0"
    assert invoice["total_cents"] == "0"
    assert invoice["balance_due_cents"] == "0"


def test_event_for_an_unrelated_collection_is_a_no_op(tmp_path):
    data_dir, object_root, runtime = _install(tmp_path)
    result = object_execution.execute_object(
        runtime,
        object_execution.ObjectExecutionRequest(
            "system_invoice_totals",
            method="EVENT",
            payload={"event": "notes.record.created", "collection": "notes",
                     "record_id": "n1", "action": "created"},
        ),
        roots=[object_root],
    )
    assert result.ok is True
    assert result.result["skipped"] == "not an invoice_lines event"


# -- Guarded status transitions -------------------------------------------
#
# Exercised directly against object_records' own guard (the same function
# update_collection_record calls internally) rather than round-tripping
# through the full HTTP server for one field's worth of behavior --
# requires the schema actually installed in a data dir first, since
# get_schema resolves from base_dir, not from package source.

def test_owner_may_move_draft_to_sent(tmp_path):
    data_dir, _object_root, _runtime = _install(tmp_path)
    subject = object_permissions.PermissionSubject(user_id="u1")
    existing = {"status": "draft", "owner_id": "u1"}
    updated = {"status": "sent", "owner_id": "u1"}

    object_records._validate_field_transitions(
        "invoices", existing, updated, base_dir=data_dir, roots=None, subject=subject,
    )  # no exception == allowed


def test_who_moves_the_status_is_the_field_permission_not_a_guard(tmp_path):
    """app-invoices 0.15.0 dropped the owner_id guards: the owner of a
    machine-raised invoice is the customer it bills, so "the owner may send
    it" was "the customer may mark it paid". A move is valid for any writer
    the status field's permissions let write it (staff over the API; the
    platform's reactions in process); the guard no longer decides."""
    data_dir, _object_root, _runtime = _install(tmp_path)
    subject = object_permissions.PermissionSubject(user_id="staff", roles=("manager",))
    object_records._validate_field_transitions(
        "invoices", {"status": "draft", "owner_id": "u1"},
        {"status": "sent", "owner_id": "u1"}, base_dir=data_dir, roots=None, subject=subject,
    )  # no exception == allowed
    status = next(f for f in object_schemas.get_schema("invoices", base_dir=data_dir)["fields"]
                  if f["name"] == "status")
    assert status["permissions"]["default"] == "read"
    assert set(status["permissions"]["edit"]) == {"role:manager", "role:admin"}


def test_paid_and_void_are_terminal(tmp_path):
    data_dir, _object_root, _runtime = _install(tmp_path)
    subject = object_permissions.PermissionSubject(user_id="u1")

    for terminal_status in ("paid", "void"):
        existing = {"status": terminal_status, "owner_id": "u1"}
        updated = {"status": "draft", "owner_id": "u1"}
        with pytest.raises(object_records.InvalidRecordPayloadError):
            object_records._validate_field_transitions(
                "invoices", existing, updated, base_dir=data_dir, roots=None, subject=subject,
            )


def test_sent_to_partial_then_partial_to_paid_is_a_legal_path(tmp_path):
    data_dir, _object_root, _runtime = _install(tmp_path)
    subject = object_permissions.PermissionSubject(user_id="u1")

    object_records._validate_field_transitions(
        "invoices", {"status": "sent", "owner_id": "u1"}, {"status": "partial", "owner_id": "u1"},
        base_dir=data_dir, roots=None, subject=subject,
    )
    object_records._validate_field_transitions(
        "invoices", {"status": "partial", "owner_id": "u1"}, {"status": "paid", "owner_id": "u1"},
        base_dir=data_dir, roots=None, subject=subject,
    )
