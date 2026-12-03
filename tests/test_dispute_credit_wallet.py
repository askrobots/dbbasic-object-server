"""Whose wallet a dispute's store credit lands in.

action_resolve_dispute took a body wallet_id and wrote the credit into
whatever wallet that named: no owner, kind or active check. Whoever was
resolving a real complaint could send the customer's credit to their own
wallet, a friend's, or a gift card, and an unknown id answered
`no_such_wallet` where somebody else's wallet answered nothing of the
kind, so the door also said which wallet ids exist.

The rule now: the credit lands in a wallet of the ORDER's customer (the
dispute's customer_email only when there is no order). A wallet_id picks
among that customer's active balance / store_credit wallets; anything
else gets the same answer as a customer with no wallet, byte for byte,
and writes nothing. Only an admin may name another wallet.
"""

import json

import object_identity
import object_permission_store
import object_permissions
import object_records

import test_disputes as td

ADMIN = {"user_id": "boss", "roles": ["admin"]}


def _wallet(data_dir, wallet_id, owner, **fields):
    record = {"id": wallet_id, "owner_id": owner, "is_active": "true"}
    record.update(fields)
    return object_records.create_collection_record("wallets", record,
                                                   base_dir=data_dir)


def _credit(root, **payload):
    payload.setdefault("dispute_id", "dis-1")
    payload.setdefault("resolution_kind", "credit")
    payload.setdefault("amount_cents", "500")
    return td.resolve(root, **payload)


def _still_open(data_dir):
    row = object_records.get_collection_record("disputes", "dis-1",
                                               base_dir=data_dir)
    return row["status"] == "open" and row["resolution_claim"] == ""


def test_a_wallet_id_naming_somebody_elses_wallet_is_refused_and_writes_nothing(
        tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)                                   # ada's own
    _wallet(data_dir, "wal-clerk", "clerk@example.test")
    refused = _credit(root, wallet_id="wal-clerk")
    assert refused["status"] == 409
    assert refused["missing_wallet"] == "no_wallet_for_customer"
    assert td.entries(data_dir) == []
    assert _still_open(data_dir)


def test_an_unknown_wallet_id_gets_the_byte_identical_answer(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)
    _wallet(data_dir, "wal-clerk", "clerk@example.test")
    somebody_elses = _credit(root, wallet_id="wal-clerk")
    unknown = _credit(root, wallet_id="wal-does-not-exist")
    assert repr(unknown) == repr(somebody_elses)
    assert td.entries(data_dir) == []


def test_a_gift_card_is_not_the_customers_wallet(tmp_path, monkeypatch):
    """A gift card's owner_id is the shop and it is spent by whoever holds
    the code: crediting one hands the money to a bearer, not the customer.
    Refused even when the card's owner field carries the customer's own
    email."""
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)
    _wallet(data_dir, "gc-shop", "shop", kind="gift_card", code="GC-1")
    _wallet(data_dir, "gc-ada", "ada@example.test", kind="gift_card", code="GC-2")
    for card in ("gc-shop", "gc-ada"):
        refused = _credit(root, wallet_id=card)
        assert refused["missing_wallet"] == "no_wallet_for_customer", card
    assert td.entries(data_dir) == []


def test_no_gift_card_or_inactive_wallet_is_picked_by_default(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    _wallet(data_dir, "gc-ada", "ada@example.test", kind="gift_card", code="GC-2")
    _wallet(data_dir, "wal-off", "ada@example.test", is_active="false")
    refused = _credit(root)
    assert refused["missing_wallet"] == "no_wallet_for_customer"
    refused = _credit(root, wallet_id="wal-off")
    assert refused["missing_wallet"] == "no_wallet_for_customer"
    assert td.entries(data_dir) == []


def test_the_customers_second_wallet_is_selectable(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)
    _wallet(data_dir, "wal-2", "ada@example.test", kind="store_credit")
    result = _credit(root, wallet_id="wal-2")
    assert result["ok"] is True, result
    assert [row["wallet_id"] for row in td.entries(data_dir)] == ["wal-2"]


def test_a_wallet_keyed_by_the_customers_user_id_is_found(tmp_path, monkeypatch):
    """Wallets are owned by a user id; checkout stamps an order with the
    email only. The email resolves to the one ACTIVE user carrying it."""
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    object_identity.create_user({"user_id": "usr_ada", "email": "Ada@Example.test",
                                 "status": "active"}, base_dir=data_dir)
    _wallet(data_dir, "wal-u", "usr_ada")
    result = _credit(root)
    assert result["ok"] is True, result
    assert [row["wallet_id"] for row in td.entries(data_dir)] == ["wal-u"]


def test_an_unverified_or_ambiguous_email_resolves_to_nobody(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    object_identity.create_user({"user_id": "usr_pending", "email": "ada@example.test",
                                 "status": "pending"}, base_dir=data_dir)
    _wallet(data_dir, "wal-p", "usr_pending")
    assert _credit(root)["missing_wallet"] == "no_wallet_for_customer"
    object_identity.create_user({"user_id": "usr_a1", "email": "ada@example.test",
                                 "status": "active"}, base_dir=data_dir)
    object_identity.create_user({"user_id": "usr_a2", "email": "ada@example.test",
                                 "status": "active"}, base_dir=data_dir)
    _wallet(data_dir, "wal-a1", "usr_a1")
    assert _credit(root)["missing_wallet"] == "no_wallet_for_customer"
    assert td.entries(data_dir) == []


def test_an_admin_may_name_another_wallet(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    _wallet(data_dir, "wal-other", "someone@example.test")
    result = _credit(root, wallet_id="wal-other", _identity=ADMIN)
    assert result["ok"] is True, result
    assert [row["wallet_id"] for row in td.entries(data_dir)] == ["wal-other"]


def test_editing_the_disputes_email_does_not_redirect_when_there_is_an_order(
        tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)                                   # ada's, the order's customer
    _wallet(data_dir, "wal-clerk", "clerk@example.test")
    object_records.update_collection_record(
        "disputes", "dis-1", {"customer_email": "clerk@example.test"},
        base_dir=data_dir, actor="test")
    refused = _credit(root, wallet_id="wal-clerk")
    assert refused["missing_wallet"] == "no_wallet_for_customer"
    result = _credit(root)
    assert result["ok"] is True, result
    assert [row["wallet_id"] for row in td.entries(data_dir)] == ["wal-1"]


def test_without_an_order_the_disputes_email_names_the_customer(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch,
                                            order_id="", payment_id="pay-1")
    td.wallet(data_dir)
    _wallet(data_dir, "wal-clerk", "clerk@example.test")
    assert _credit(root, wallet_id="wal-clerk")["missing_wallet"] == \
        "no_wallet_for_customer"
    result = _credit(root)
    assert result["ok"] is True, result
    assert [row["wallet_id"] for row in td.entries(data_dir)] == ["wal-1"]


def test_a_signed_in_customer_cannot_credit_themselves_from_their_own_payment(
        tmp_path, monkeypatch):
    """A registered customer may write their own dispute, and may own the
    payment row, but payments are not theirs to update (app-payments opts
    the owner fallback out), so nothing they paid counts toward a ceiling
    they can spend."""
    data_dir, root = td.setup_env(tmp_path, monkeypatch)
    # The rules these packages ship, installed as a real server has them:
    # the opt-out that matters is app-payments' owner_fallback deny.
    payload = object_permissions.policy_to_dict(
        object_permission_store.load_policy(data_dir))
    for package in ("app-payments", "app-disputes", "app-billing"):
        rules = json.loads((td.PACKAGES / package / "permissions" / "rules.json")
                           .read_text())["rules"]
        payload["rules"].extend(rules)
    object_permission_store.replace_policy(payload, data_dir)
    object_records.create_collection_record(
        "invoices",
        {"id": "inv-c", "number": "C-1", "customer_name": "Cust",
         "customer_email": "cust", "status": "sent", "issue_date": "2026-07-01",
         "due_date": "2026-07-15", "subtotal_cents": "3600",
         "total_cents": "3600", "owner_id": "cust"},
        base_dir=data_dir)
    object_records.create_collection_record(
        "payments",
        {"id": "pay-c", "invoice_id": "inv-c", "amount_cents": "3600", "method": "card",
         "received_on": "2026-07-02", "status": "received", "owner_id": "cust"},
        base_dir=data_dir)
    td.dispute(data_dir, "dis-1", order_id="", payment_id="pay-c", kind="payment",
               customer_email="cust", opened_by="cust", owner_id="cust")
    _wallet(data_dir, "wal-c", "cust")
    refused = _credit(root, amount_cents="3600", _identity={"user_id": "cust", "roles": ["cashier"]})
    assert refused["status"] == 409 and refused["ceiling_cents"] == "0", refused
    assert td.entries(data_dir) == []
