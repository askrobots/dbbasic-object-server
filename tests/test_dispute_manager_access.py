"""Who may settle a dispute, under the rules the packages really ship.

Under app-disputes 0.4.5 no ordinary staff member could pay out a dispute
somebody else had opened: updating a dispute was owner-row only, and the
resolve action also asked for update on the order, which no shipped role
holds. The fix is not a right to edit orders. role:manager and role:owner
may update every dispute, and that is the payout grant; the action then
reads the order, its bill and its payments under its own authority and
checks for itself what an order-update right used to stand in for.

Every test here installs the shipped rules of app-disputes, app-orders,
app-invoices, app-payments and app-billing -- no permissive fixture.
"""

import json

import object_access
import object_corrections
import object_records

import test_disputes as td

CASHIER = {"user_id": "cara", "roles": ["cashier"]}
OTHER_CASHIER = {"user_id": "carl", "roles": ["cashier"]}
SHIFT_LEAD = {"user_id": "sam", "roles": ["shift_lead"]}
MANAGER = {"user_id": "mo", "roles": ["manager"]}
OWNER = {"user_id": "olive", "roles": ["owner"]}
CUSTOMER = {"user_id": "ada", "roles": ["registered"]}

SHIPPED = ("app-orders", "app-invoices", "app-payments", "app-billing")


def shop(tmp_path, monkeypatch, *, cents=3600, total=None, before=None,
         **dispute_fields):
    """A shop sale paid at checkout, a dispute about it opened by cashier
    cara, and the customer's wallet."""
    data_dir, root = td.setup_env(tmp_path, monkeypatch)
    td.install_rules(data_dir, *SHIPPED)
    td.product(data_dir)
    extra = {"total_cents": total} if total is not None else {}
    td.order(data_dir, **extra)
    td.order_line(data_dir, "line-1")
    td.paid(data_dir, cents=cents)
    if before is not None:
        before(data_dir)
    fields = {"owner_id": "cara", "opened_by": "cara"}
    fields.update(dispute_fields)
    td.dispute(data_dir, **fields)
    td.wallet(data_dir)
    return data_dir, root


def resolve(root, identity, **payload):
    payload.setdefault("dispute_id", "dis-1")
    return td.resolve(root, _identity=identity, **payload)


def status(data_dir, dispute_id="dis-1"):
    return object_records.get_collection_record(
        "disputes", dispute_id, base_dir=data_dir)["status"]


# --- a manager settles a dispute a cashier opened ------------------------------

def test_a_manager_credits_a_dispute_a_cashier_opened_once(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    done = resolve(root, MANAGER, resolution_kind="credit", amount_cents="1200",
                   note="Parcel lost; credit instead of a resend")
    assert done.get("ok") is True, done
    assert status(data_dir) == "resolved"
    [entry] = td.entries(data_dir)
    assert entry["wallet_id"] == "wal-1" and entry["amount_minor"] == "1200"
    row = object_records.get_collection_record("disputes", "dis-1", base_dir=data_dir)
    assert row["resolved_by"] == "mo"

    again = resolve(root, MANAGER, resolution_kind="credit", amount_cents="1200")
    assert again["ok"] is True and "already resolved" in again["note"]
    assert len(td.entries(data_dir)) == 1


def test_a_manager_refunds_a_dispute_a_cashier_opened(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    done = resolve(root, MANAGER, resolution_kind="refund", amount_cents="1200")
    assert done.get("ok") is True, done
    [refund] = td.refunds(data_dir)
    # The refund is the money's account's (the shop's), not the cashier's
    # who typed the dispute.
    assert refund["payment_id"] == "pay-1" and refund["owner_id"] == "shop"
    assert resolve(root, MANAGER, resolution_kind="refund",
                   amount_cents="1200")["ok"] is True
    assert len(td.refunds(data_dir)) == 1


def test_the_owner_role_may_settle_too(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    done = resolve(root, OWNER, resolution_kind="credit", amount_cents="500")
    assert done.get("ok") is True, done
    assert len(td.entries(data_dir)) == 1


def test_a_manager_holds_no_right_to_edit_orders(tmp_path, monkeypatch):
    """The payout works without one, and none was added: the shipped rules
    still refuse a manager an update of the order."""
    data_dir, _ = shop(tmp_path, monkeypatch)
    order = object_records.get_collection_record("orders", "ord-1", base_dir=data_dir)
    for identity in (MANAGER, OWNER, CASHIER, SHIFT_LEAD):
        access = object_access.Access(identity, base_dir=data_dir)
        assert access.can("read", "orders", order), identity
        assert not access.can("update", "orders", order), identity
    rules = json.loads((td.APP_DISPUTES_DIR / "permissions" / "rules.json").read_text())
    assert not [r for r in rules["rules"]
                if r.get("collection") in ("orders", "order_lines", "invoices", "payments")]


# --- who may not ------------------------------------------------------------------

def test_a_cashier_cannot_resolve_somebody_elses_dispute(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    for kind, extra in (("credit", {"amount_cents": "500"}),
                        ("refund", {"amount_cents": "500"}),
                        ("no_action", {"note": "not ours"})):
        refused = resolve(root, OTHER_CASHIER, resolution_kind=kind, **extra)
        assert refused["status"] == 404, (kind, refused)
    assert status(data_dir) == "open"
    assert td.entries(data_dir) == [] and td.refunds(data_dir) == []


def test_a_shift_lead_cannot_pay_out_even_their_own_dispute(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch, owner_id="sam", opened_by="sam")
    refused = resolve(root, SHIFT_LEAD, resolution_kind="credit", amount_cents="500")
    assert refused["status"] == 403 and refused["code"] == "payout_needs_manager"
    assert td.entries(data_dir) == []
    closed = resolve(root, SHIFT_LEAD, resolution_kind="no_action", note="found it")
    assert closed["ok"] is True


def test_a_customer_cannot_run_the_action(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch, owner_id="ada", opened_by="ada")
    for identity in (CUSTOMER, {"user_id": "ada"}, None):
        refused = resolve(root, identity, resolution_kind="credit", amount_cents="500")
        assert refused["status"] in (401, 403), (identity, refused)
    assert td.entries(data_dir) == [] and status(data_dir) == "open"


def test_role_grants_does_not_count_owning_the_row(tmp_path, monkeypatch):
    data_dir, _ = shop(tmp_path, monkeypatch)
    row = object_records.get_collection_record("disputes", "dis-1", base_dir=data_dir)
    cara = object_access.Access(CASHIER, base_dir=data_dir)
    assert cara.can("update", "disputes", row)          # her own row
    assert not object_corrections.role_grants(cara, "update", collection="disputes", record=row)
    mo = object_access.Access(MANAGER, base_dir=data_dir)
    assert object_corrections.role_grants(mo, "update", collection="disputes", record=row)


# --- what a payout may come out of ------------------------------------------------

def test_an_order_naming_another_accounts_bill_pays_nothing(tmp_path, monkeypatch):
    """orders.invoice_id is not a validated pointer: mallory's own order names
    the shop's bill. A manager settling a dispute about it must not measure a
    credit in, or refund from, the shop's money."""
    def mallorys_order(data_dir):
        td.order(data_dir, "ord-m", owner="mallory", number="SO-M", invoice_id="inv-1",
                 customer_email="mallory@example.test")
    data_dir, root = shop(tmp_path, monkeypatch, order_id="ord-m", before=mallorys_order)
    td.wallet(data_dir, "wal-m", owner="mallory@example.test")
    for kind in ("credit", "refund", "replacement"):
        refused = resolve(root, MANAGER, resolution_kind=kind, amount_cents="1200")
        assert refused["status"] == 409 and refused["code"] == "order_mismatch", (kind, refused)
    assert td.entries(data_dir) == [] and td.refunds(data_dir) == []
    assert [row["id"] for row in td.orders(data_dir)] == ["ord-1", "ord-m"]
    assert status(data_dir) == "open"


def test_a_payment_that_is_not_on_the_disputes_order_pays_nothing(tmp_path, monkeypatch):
    def another_sale(data_dir):
        object_records.create_collection_record(
            "invoices",
            {"id": "inv-x", "number": "X-1", "customer_name": "Someone",
             "customer_email": "x@example.test", "status": "sent",
             "issue_date": "2026-07-01", "due_date": "2026-07-15",
             "subtotal_cents": "9900", "total_cents": "9900", "owner_id": "shop"},
            base_dir=data_dir)
        object_records.create_collection_record(
            "payments",
            {"id": "pay-x", "invoice_id": "inv-x", "amount_cents": "9900",
             "method": "card", "received_on": "2026-07-02", "status": "received",
             "owner_id": "shop"},
            base_dir=data_dir)
    data_dir, root = shop(tmp_path, monkeypatch, payment_id="pay-x", before=another_sale)
    for kind in ("credit", "refund"):
        refused = resolve(root, MANAGER, resolution_kind=kind, amount_cents="5000")
        assert refused["status"] == 409 and refused["code"] == "order_mismatch", (kind, refused)
    assert td.entries(data_dir) == [] and td.refunds(data_dir) == []


def test_a_bill_of_another_order_pays_nothing(tmp_path, monkeypatch):
    """The bill says which order it bills (source_order_id); an order naming
    a bill raised for a different order of the same account is refused."""
    data_dir, root = shop(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "invoices", "inv-1", {"source_order_id": "ord-other"}, base_dir=data_dir,
        actor="test")
    refused = resolve(root, MANAGER, resolution_kind="credit", amount_cents="500")
    assert refused["status"] == 409 and refused["code"] == "order_mismatch", refused
    assert td.entries(data_dir) == []


def test_a_credit_over_what_was_paid_is_refused(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    refused = resolve(root, MANAGER, resolution_kind="credit", amount_cents="3601")
    assert refused["status"] == 409 and refused["code"] == "credit_over_ceiling", refused
    assert refused["ceiling_cents"] == "3600"
    assert td.entries(data_dir) == [] and status(data_dir) == "open"
    assert resolve(root, MANAGER, resolution_kind="credit",
                   amount_cents="3600")["ok"] is True


def test_a_credit_never_exceeds_the_orders_total(tmp_path, monkeypatch):
    """Paid 36.00 against a 30.00 order (a double tap at the till): the
    excess is the payment's to refund, not the dispute's to credit."""
    data_dir, root = shop(tmp_path, monkeypatch, total=3000)
    refused = resolve(root, MANAGER, resolution_kind="credit", amount_cents="3001")
    assert refused["status"] == 409 and refused["ceiling_cents"] == "3000", refused
    assert td.entries(data_dir) == []


def test_earlier_credits_on_the_order_come_off_the_ceiling(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    td.dispute(data_dir, "dis-2", owner_id="carl", opened_by="carl",
               summary="Mug chipped")
    assert resolve(root, MANAGER, dispute_id="dis-2", resolution_kind="credit",
                   amount_cents="2000")["ok"] is True
    refused = resolve(root, MANAGER, resolution_kind="credit", amount_cents="1601")
    assert refused["status"] == 409 and refused["ceiling_cents"] == "1600", refused
    assert len(td.entries(data_dir)) == 1


def test_a_currency_mismatch_is_still_refused_for_a_manager(tmp_path, monkeypatch):
    data_dir, root = shop(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "orders", "ord-1", {"currency": "EUR"}, base_dir=data_dir,
        preserve_read_only=True)
    refused = resolve(root, MANAGER, resolution_kind="credit", amount_cents="500")
    assert refused["status"] == 409 and refused["code"] == "currency_mismatch", refused
    assert td.entries(data_dir) == []
