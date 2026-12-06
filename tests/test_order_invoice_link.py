"""An order's invoice_id is a pointer at money, and nothing checked it.

`orders.invoice_id` is a plain text field: no relation, no existence check, and
a registered user may create and update their own orders. The reactions that
run when an invoice is paid find "the order for this invoice" by scanning orders
for that invoice_id and taking the first. So mallory pointed an order of her own
at the shop's invoice; when the shop's customer paid it, system_gift_card_issue
read HER order's lines, and opened a gift card for her own 1,000,000 "gift card"
line, funded by a 5,000 payment she had nothing to do with. The same join is how
action_resolve_dispute and action_disposition_return found a payment to refund
(tests/test_disputes.py, tests/test_returns.py), how system_shop_fulfillment
picked the order to ship, and how the order tracking page found the invoice
whose pay link (its portal capability) it shows.

Each reader now takes only an order and invoice with one owner: checkout writes
both under the shop's owner, so anything else is no part of the sale. Making
invoice_id a validated relation (so relation.requires could refuse it at the
API) was weighed and not done: object_records re-validates every field on every
write, so an order whose invoice was later deleted could no longer change
status, and orders are routinely written before their invoice exists.
"""

import importlib.util
import json
from pathlib import Path

import object_access
import object_records
from conftest import stage_collection
from test_findings_money_gates import run_object

ROOT = Path(__file__).resolve().parents[1]


def _env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for package, name in (("app-billing", "wallets"), ("app-billing", "wallet_entries"),
                          ("app-settings", "app_settings"), ("app-catalog", "products"),
                          ("app-orders", "orders"), ("app-orders", "order_lines"),
                          ("app-invoices", "invoices"), ("app-payments", "payments"),
                          ("app-payments", "refunds")):
        stage_collection(data, package, name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    return data


def _hijacked_invoice(data):
    make = lambda c, r: object_records.create_collection_record(c, r, base_dir=data)
    # Mallory's order exists first, as any older order would.
    make("products", {"id": "gcm", "name": "Her card", "price_cents": "1000000",
                      "is_gift_card": "true", "product_type": "digital", "owner_id": "mallory"})
    make("orders", {"id": "om", "number": "M-1", "customer_name": "M", "owner_id": "mallory"})
    make("order_lines", {"id": "olm", "order_id": "om", "product_id": "gcm", "description": "card",
                         "quantity": "1", "unit_price_cents": "1000000",
                         "line_total_cents": "1000000", "owner_id": "mallory"})
    # The shop's real sale.
    make("products", {"id": "gc", "name": "Gift Card $50", "price_cents": "5000",
                      "is_gift_card": "true", "product_type": "digital", "owner_id": "shop"})
    make("invoices", {"id": "inv1", "number": "INV-1", "customer_name": "Ada",
                      "total_cents": "5000", "status": "sent", "owner_id": "shop"})
    make("orders", {"id": "o1", "number": "SO-1", "customer_name": "Ada", "invoice_id": "inv1",
                    "owner_id": "shop"})
    make("order_lines", {"id": "ol1", "order_id": "o1", "product_id": "gc",
                         "description": "Gift Card $50", "quantity": "1",
                         "unit_price_cents": "5000", "line_total_cents": "5000",
                         "owner_id": "shop"})
    # Her own order re-pointed at the shop's invoice: a PUT the old schema took.
    object_records.update_collection_record("orders", "om", {"invoice_id": "inv1"},
                                            base_dir=data, actor="mallory")
    payment = make("payments", {"id": "pay1", "invoice_id": "inv1", "amount_cents": "5000",
                                "method": "card", "received_on": "2026-07-24",
                                "status": "received", "owner_id": "shop"})
    return {"event": "payments.record.created", "collection": "payments",
            "record_id": "pay1", "action": "create", "record": payment}


def test_paying_the_shops_invoice_issues_the_shops_gift_card_not_one_for_an_order_pointing_at_it(
        tmp_path, monkeypatch):
    data = _env(tmp_path, monkeypatch)
    event = _hijacked_invoice(data)
    result = run_object("system_gift_card_issue", dict(event), "app-billing", method="EVENT")
    assert result.ok, result
    wallets = object_records.read_collection_records("wallets", base_dir=data)
    assert [w["owner_id"] for w in wallets] == ["shop"]
    credits = [int(row["amount_minor"])
               for row in object_records.read_collection_records("wallet_entries", base_dir=data)]
    assert credits == [5000]


def _module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_order_an_invoice_settles_is_one_its_owner_owns(tmp_path, monkeypatch):
    """system_shop_fulfillment confirms and ships "the order for this
    invoice"; it took mallory's, so the shop's customer's payment shipped her
    order. Both reactions use the same join."""
    data = _env(tmp_path, monkeypatch)
    _hijacked_invoice(data)
    for path in ("packages/app-billing/objects/system/gift_card_issue.py",
                 "packages/app-shop/objects/system/shop_fulfillment.py"):
        order = _module(ROOT / path)._order_for_invoice(data, "inv1")
        assert order is not None and order["id"] == "o1", (path, order)


def test_an_orders_tracking_page_does_not_show_somebody_elses_invoice(tmp_path, monkeypatch):
    """site_order_status puts the invoice's pay link -- its portal token, the
    capability to the customer's bill -- on the order's own page. Mallory's
    order pointed at the shop's invoice showed her the shop customer's."""
    data = _env(tmp_path, monkeypatch)
    _hijacked_invoice(data)
    status = _module(ROOT / "packages/app-orders/objects/site/order_status.py")
    orders = {row["id"]: row for row in object_records.read_collection_records("orders", base_dir=data)}
    access = object_access.Access(None, base_dir=data)  # the tracking page's anonymous visitor
    assert status._invoice_for(data, orders["om"], access=access) is None
    assert status._invoice_for(data, orders["o1"], access=access)["id"] == "inv1"
