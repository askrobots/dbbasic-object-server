"""The counter café (manager history and per-action scopes); see tests/corner_cup_helpers.py.

Split from the former tests/test_corner_cup.py: the Haiku "Corner Cup" simulation,
through the HTTP API in process, permission enforcement on."""

from __future__ import annotations

import json

import pytest

import object_records

from corner_cup_helpers import (  # noqa: F401
    ROOT,
    cafe,
    _cafe_box,
    _correct,
    _get,
    _goodwill,
    _line_of,
    _lines,
    _paid_sale,
    _put,
    _rows,
    _sell,
    _setting,
    _void,
    _waste,
)


# --- 9. managers read the history, with the reason; complaints per customer ---------


def _history(box, user, **payload):
    return box.call(user, "POST", "/objects/action_counter_history", payload)


def test_a_manager_reads_who_voided_what_and_why_without_the_admin_token(cafe):
    """The change log was admin-token only and never said why: Corner
    Cup's managers borrowed the owner's login to ask who changed a line."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    assert _void(cafe, tea["id"], note="changed their mind")[0] == 200
    status, body = _history(cafe, "lee", collection="order_lines", record_id=tea["id"])
    assert status == 200, body
    [void] = [c for c in body["changes"] if c["action"] == "update"]
    assert void["actor"] == "action_counter_void:cara"
    assert void["message"] == "void (customer_error): changed their mind"
    status, body = _history(cafe, "lee", collection="invoice_lines")
    assert any(c["message"].startswith("void (customer_error)") for c in body["changes"])
    # A cashier reads the records but not their history; nobody reads the
    # history of a collection outside the shop's sales through this door.
    assert _history(cafe, "cara", collection="order_lines")[0] == 403
    assert _history(cafe, "lee", collection="app_settings")[0] == 400


def test_the_history_hides_a_field_the_caller_may_not_read(cafe):
    """A shift lead who may open an order but not its customer's name must not
    read the name in the history either, nor see that it changed."""
    schema_path = cafe.data_dir / "schemas" / "orders.json"
    schema = json.loads(schema_path.read_text())
    for field in schema["fields"]:
        if field["name"] == "customer_name":
            field["permissions"] = {"role:shift_lead": "hidden"}
    schema_path.write_text(json.dumps(schema))
    order = _put(cafe, "orders", number="O-7", customer_name="Mrs Vane")
    object_records.update_collection_record(
        "orders", order["id"], {"customer_name": "Mrs Vane-Tempest", "number": "O-8"},
        base_dir=cafe.data_dir, actor="mo")
    assert "customer_name" not in cafe.call("lee", "GET", f"/collections/orders/records/{order['id']}")[1]["record"]
    status, body = _history(cafe, "lee", collection="orders", record_id=order["id"])
    assert status == 200 and body["changes"]
    assert "Vane" not in json.dumps(body)
    [update] = [c for c in body["changes"] if c["action"] == "update"]
    assert update["changed_fields"] == ["number"]
    # the manager's role is not restricted: they read it all
    status, body = _history(cafe, "mo", collection="orders", record_id=order["id"])
    assert "Vane-Tempest" in json.dumps(body)


def test_the_history_is_whole_when_permissions_are_not_enforced():
    """The records API serves the same caller every field with enforcement
    off, so the history is not narrower."""
    with _cafe_box(enforce=False) as box:
        schema_path = box.data_dir / "schemas" / "orders.json"
        schema = json.loads(schema_path.read_text())
        for field in schema["fields"]:
            if field["name"] == "customer_name":
                field["permissions"] = {"role:shift_lead": "hidden"}
        schema_path.write_text(json.dumps(schema))
        order = _put(box, "orders", number="O-7", customer_name="Mrs Vane")
        status, body = _history(box, "lee", collection="orders", record_id=order["id"])
        assert status == 200 and "Mrs Vane" in json.dumps(body)


def test_the_history_shows_only_records_the_caller_may_read(cafe):
    _put(cafe, "orders", number="PO-9", customer_name="Mill", doc_type="purchase")
    cafe.add_user("stranger", roles=["shift_lead"])
    status, body = _history(cafe, "stranger", collection="orders")
    assert status == 200 and body["changes"]          # staff read every order
    cafe.add_user("nobody")
    status, body = cafe.call("nobody", "POST", "/objects/action_counter_history",
                             {"collection": "orders"})
    assert status == 403, body


def test_an_http_write_can_say_why_and_the_history_keeps_it(cafe):
    import asyncio
    from scripts import try_package
    cafe.add_user("shop", roles=["manager"])
    sale = _sell(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    headers = cafe.headers("shop") + [("x-dbbasic-change-reason", "no croutons, allergy")]
    status, _ = asyncio.run(try_package._asgi(
        f"/collections/order_lines/records/{soup['id']}", "PUT", "",
        b'{"line_note": "no croutons"}', headers))
    assert status == 200
    status, body = _history(cafe, "mo", collection="order_lines", record_id=soup["id"])
    assert body["changes"][0]["message"] == "no croutons, allergy"


def test_complaints_per_customer_per_month(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    regular = _paid_sale(cafe, ("soup", "1"), ("tea", "1"), email="Reg@Example.test")
    other = _paid_sale(cafe, ("tea", "1"), email="once@example.test")
    assert _correct(cafe, _line_of(cafe, regular, "soup")["id"], user="mo",
                    reason_code="quality")[0] == 200
    assert cafe.call("cara", "POST", "/objects/action_counter_remake",
                     {"order_line_id": _line_of(cafe, regular, "tea")["id"],
                      "reason_code": "quality"})[0] == 200
    assert _goodwill(cafe, order_id=regular["order_id"])[0] == 201
    _put(cafe, "disputes", kind="product", order_id=other["order_id"],
         customer_email="once@example.test", summary="Cold tea")
    status, body = cafe.call("mo", "POST", "/objects/action_counter_customer_history", {})
    assert status == 200, body
    top, second = body["customers"]
    assert top["customer"] == "reg@example.test" and top["complaints"] == 3
    [month] = top["months"]
    assert (month["refunds"], month["refunded_cents"], month["remakes"], month["goodwill"]) == (
        1, 650, 1, 1)
    assert second == {"customer": "once@example.test", "complaints": 1,
                      "months": [{**second["months"][0], "disputes": 1, "complaints": 1}]}
    status, body = cafe.call("mo", "POST", "/objects/action_counter_customer_history",
                             {"customer_email": "once@example.test"})
    assert [c["customer"] for c in body["customers"]] == ["once@example.test"]
    assert cafe.call("cara", "POST", "/objects/action_counter_customer_history", {})[0] == 403


# --- 10. the action is the grant, so each action checks its own scope ---------------
#
# The counter actions write payments, credit notes, refunds and stock moves
# pointing at records the caller may only read; that is deliberate (see
# counter_pay's docstring and docs/permissions-model.md "Pointing at a record
# you may not act on"). So the action, not the relation check, says who it is
# for and what it may touch. A reviewer showed on 0.8.0 that it did not:
# with enforcement off a plain user ran them, and a cashier paid draft and
# void invoices.


def _counter_actions():
    import json
    manifest = json.loads((ROOT / "packages" / "app-counter" / "dbbasic-package.json")
                          .read_text(encoding="utf-8"))
    return sorted(o["id"] for o in manifest["objects"] if o["id"].startswith("action_"))


_WRITTEN = ("payments", "refunds", "invoices", "invoice_lines", "order_lines", "orders",
            "stock_moves", "waste_logs", "remakes", "counter_approvals")


def _snapshot(box):
    import object_collections
    out = {}
    for collection in _WRITTEN:
        try:
            out[collection] = sorted(
                (row["id"], object_records.compute_record_rev(row)) for row in _rows(box, collection))
        except object_collections.CollectionNotFoundError:
            out[collection] = []
    return out


def _customer_sale(box):
    """A counter sale whose order, lines and invoice a plain user (cust)
    owns, as a signed-in customer's own order is: owning them is what let
    one void and pay with enforcement off."""
    sale = _sell(box, ("soup", "2"), email="cust@example.test")
    for collection, rows in (("orders", [_get(box, "orders", sale["order_id"])]),
                             ("order_lines", _lines(box, "order_lines", "order_id", sale["order_id"])),
                             ("invoices", [_get(box, "invoices", sale["invoice_id"])])):
        for row in rows:
            object_records.update_collection_record(collection, row["id"], {"owner_id": "cust"},
                                                    base_dir=box.data_dir)
    return sale


@pytest.mark.parametrize("enforce", [True, False], ids=["enforcement-on", "enforcement-off"])
def test_a_plain_user_is_refused_every_counter_action(enforce):
    with _cafe_box(enforce) as box:
        _setting(box, "shop.stock_location", "shelf")
        sale = _customer_sale(box)
        line = _lines(box, "order_lines", "order_id", sale["order_id"])[0]
        _put(box, "invoices", id="own-bill", number="B-1", total_cents="5000",
             status="sent", owner_id="cust", customer_name="Cust")
        payloads = {
            "action_counter_pay": {"invoice_id": "own-bill", "method": "cash"},
            "action_counter_void": {"order_line_id": line["id"], "reason_code": "customer_error"},
            "action_counter_correct": {"order_line_id": line["id"], "reason_code": "quality"},
            "action_counter_remake": {"order_line_id": line["id"], "reason_code": "quality"},
            "action_counter_waste": {"mode": "count", "product_id": "soup", "quantity": "1",
                                     "reason_code": "quality"},
            "action_counter_hand_over": {"order_id": sale["order_id"]},
            "action_counter_history": {"collection": "orders"},
            "action_counter_customer_history": {},
        }
        # A new action in the package must be added here, with its own check.
        assert sorted(payloads) == _counter_actions()
        before = _snapshot(box)
        for object_id, payload in payloads.items():
            status, body = box.call("cust", "POST", f"/objects/{object_id}", payload)
            assert status == 403, (object_id, body)
        assert _snapshot(box) == before
        # Staff still run them whichever way enforcement is set.
        status, body = box.call("cara", "POST", "/objects/action_counter_pay",
                                {"order_id": sale["order_id"]})
        assert status == 200 and body["amount_cents"] == 1300, body
        status, body = box.call("lee", "POST", "/objects/action_counter_history",
                                {"collection": "orders"})
        assert status == 200, body


def test_a_role_the_rules_do_not_name_for_an_action_is_refused_with_enforcement_off():
    """The roles come from the installed rules for each action: a cashier
    runs the till but does not read the history, enforcement or not."""
    with _cafe_box(enforce=False) as box:
        assert box.call("cara", "POST", "/objects/action_counter_history",
                        {"collection": "orders"})[0] == 403
        assert box.call("cara", "POST", "/objects/action_counter_customer_history", {})[0] == 403
        assert box.call("admin", "POST", "/objects/action_counter_customer_history", {})[0] == 200


def test_a_cashier_pays_only_an_issued_bill_with_money_open(cafe):
    """0.8.0 skipped the issued filter when it was handed an invoice_id: a
    cashier recorded a 500,000 cash payment on a draft, a void and a credit
    note. All of them now get the answer a missing id gets, and nothing is
    written."""
    _put(cafe, "invoices", id="b2b-draft", number="B-1", total_cents="500000",
         status="draft", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-void", number="B-2", total_cents="500000",
         status="void", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-credit", number="CN-1", total_cents="500000",
         status="sent", doc_type="credit_note", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-quote", number="Q-1", total_cents="500000",
         status="sent", doc_type="quote", owner_id="mo", customer_name="Big Client")
    before = _snapshot(cafe)
    status, missing = cafe.call("cara", "POST", "/objects/action_counter_pay",
                                {"invoice_id": "no-such-bill", "amount_cents": "500000"})
    assert status == 404, missing
    for invoice_id in ("b2b-draft", "b2b-void", "b2b-credit", "b2b-quote"):
        for user in ("cara", "mo"):
            assert cafe.call(user, "POST", "/objects/action_counter_pay",
                             {"invoice_id": invoice_id, "amount_cents": "500000",
                              "method": "cash"}) == (404, missing), (invoice_id, user)
    assert _snapshot(cafe) == before
    # A normal sale still takes its payment, and not more than is open.
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "651"})
    assert status == 409, body
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"]})
    assert status == 200 and body["amount_cents"] == 650, body


def test_the_owner_role_takes_payment_at_the_counter(cafe):
    """The owner role reads invoices and has no update on them, as every
    counter role; reading is what the action needs, so the owner pays."""
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("own", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "card"})
    assert status == 200 and body["amount_cents"] == 650, body
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"


def _plant_blanket_approval(box, **row):
    """An approval naming no item, as 0.8.0 accepted and a box upgraded
    from it may still hold: written under the old schema, then the schema
    put back."""
    import json
    path = box.data_dir / "schemas" / "counter_approvals.json"
    shipped = path.read_text(encoding="utf-8")
    old = json.loads(shipped)
    for field in old["fields"]:
        field.get("validation", {}).pop("required_when", None)
    path.write_text(json.dumps(old), encoding="utf-8")
    try:
        return object_records.create_collection_record(
            "counter_approvals", {"kind": "correction", "max_amount_cents": "99999999", **row},
            base_dir=box.data_dir)
    finally:
        path.write_text(shipped, encoding="utf-8")


def test_an_approval_names_the_item_it_approves():
    """0.8.0 accepted an approval with no item and a huge limit (201), and
    the action honoured it for any item. One is now refused at creation,
    and one already on file is not honoured.

    Unenforced since app-counter 0.10.0: with enforcement on a cashier gives
    no money back at all, approval or not (the owner's decision B3b), so the
    approval path is what an unenforced box still runs, unchanged."""
    with _cafe_box(enforce=False) as cafe:
        _approval_names_the_item(cafe)


def _approval_names_the_item(cafe):
    _setting(cafe, "counter.refund_approval_threshold_cents", "0")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    # Unenforced, only the admin token writes through the records API.
    for kind in ("correction", "refund", "credit_note", "remake", "goodwill"):
        status, body = cafe.call("admin", "POST", "/collections/counter_approvals/records",
                                 {"kind": kind, "max_amount_cents": "99999999"})
        assert status == 400 and "order_line_id" in str(body), (kind, body)
    assert _rows(cafe, "counter_approvals") == []
    planted = _plant_blanket_approval(cafe, owner_id="lee")
    before = _snapshot(cafe)
    status, body = _correct(cafe, soup["id"], approval_id=planted["id"], reason_code="quality")
    assert status == 403 and "does not name the item" in body["error"], body
    assert _snapshot(cafe) == before
    assert not _get(cafe, "counter_approvals", planted["id"]).get("used_at")
    # One naming the item still works.
    status, approval = cafe.call("admin", "POST", "/collections/counter_approvals/records",
                                 {"kind": "refund", "order_line_id": soup["id"],
                                  "max_amount_cents": "650", "owner_id": "lee"})
    assert status == 201, approval
    approval_id = approval["record"]["id"] if "record" in approval else approval["id"]
    status, body = _correct(cafe, soup["id"], approval_id=approval_id, reason_code="quality")
    assert status == 200 and body["approved_by"] == "lee", body


def _approve_waste(box, user="lee", **row):
    status, body = box.call(user, "POST", "/collections/counter_approvals/records",
                            {"kind": "waste", **row})
    return status, (body.get("record", body) if isinstance(body, dict) else body)


def test_a_cashier_writes_off_a_few_alone_and_more_with_an_approval(cafe):
    """0.8.0 let a cashier write off any quantity alone (19 of 20 soups on
    the shelf). Up to counter.waste_approval_quantity (unset: 3, what the
    counter bins in an ordinary entry) needs nobody; above it, a waste
    approval naming the product, spent once."""
    _setting(cafe, "shop.stock_location", "shelf")
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="3")
    assert status == 200, body
    before = _snapshot(cafe)
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="4")
    assert status == 403 and body["approval_required"] is True, body
    assert _snapshot(cafe) == before
    # An approval must name the product and how many.
    assert _approve_waste(cafe, max_quantity="10")[0] == 400
    assert _approve_waste(cafe, product_id="soup")[0] == 400
    assert _approve_waste(cafe, user="cara", product_id="soup", max_quantity="10")[0] == 403
    status, tea_ok = _approve_waste(cafe, product_id="tea", max_quantity="10")
    assert status == 201, tea_ok
    status, small = _approve_waste(cafe, product_id="soup", max_quantity="5")
    assert status == 201, small
    status, approval = _approve_waste(cafe, product_id="soup", max_quantity="10")
    assert status == 201, approval
    sale = _sell(cafe, ("soup", "1"))
    status, refund_ok = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                  {"kind": "correction", "max_amount_cents": "99999",
                                   "order_line_id": _line_of(cafe, sale, "soup")["id"]})
    assert status == 201, refund_ok
    refund_ok = refund_ok["record"]
    before = _snapshot(cafe)
    for wrong in (tea_ok, small, refund_ok):
        status, body = _waste(cafe, mode="count", product_id="soup", quantity="10",
                              approval_id=wrong["id"])
        assert status == 403, (wrong, body)
    assert _snapshot(cafe) == before
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="10",
                          approval_id=approval["id"])
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["approval_id"] == approval["id"] and row["quantity"] == "10"
    assert _get(cafe, "counter_approvals", approval["id"])["used_for"] == f"waste_logs/{row['id']}"
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="4",
                          approval_id=approval["id"])
    assert status == 403 and "already been used" in body["error"], body
    # A shift lead approves their own, as with corrections.
    assert _waste(cafe, user="lee", mode="count", product_id="soup", quantity="4")[0] == 200


def test_the_waste_limit_is_a_setting_and_fails_closed(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    _setting(cafe, "counter.waste_approval_quantity", "1")
    assert _waste(cafe, mode="count", product_id="soup", quantity="1")[0] == 200
    assert _waste(cafe, mode="count", product_id="soup", quantity="2")[0] == 403
    [setting] = [r for r in _rows(cafe, "app_settings")
                 if r["key"] == "counter.waste_approval_quantity"]
    object_records.update_collection_record("app_settings", setting["id"], {"value": "lots"},
                                            base_dir=cafe.data_dir)
    assert _waste(cafe, mode="count", product_id="soup", quantity="1")[0] == 403


def test_waste_reads_the_product_as_the_action_and_confirms_no_ids():
    """0.8.0 read the product unchecked for any signed-in caller, and its
    404 named the id, so anybody could confirm which products exist. The
    action is the grant: a staff member wastes a product they cannot read
    over the record API (no read grant on products was added for this), a
    caller who is not staff is refused before any product lookup, and a
    missing id gets one answer, the same for every staff role. A deny rule
    the box writes for a role on a product still wins."""
    import dataclasses
    import object_permission_store
    import object_permissions
    for enforce in (True, False):
        with _cafe_box(enforce) as box:
            _setting(box, "shop.stock_location", "shelf")
            # The till cannot read the catalogue over the record API...
            import object_access
            till = object_access.Access({"user_id": "cara", "roles": ["cashier"]},
                                        base_dir=box.data_dir)
            assert till.get("products", "soup") is None
            if enforce:
                assert box.call("cara", "GET", "/collections/products/records/soup")[0] in (403, 404)
            # ...and still writes off what it binned.
            status, body = _waste(box, mode="count", product_id="soup", quantity="1")
            assert status == 200, (enforce, body)
            before = _snapshot(box)
            answers = {}
            for user in ("cara", "lee", "mo", "own"):
                status, body = _waste(box, user=user, mode="count",
                                      product_id="no-such-product", quantity="1")
                assert status == 404 and "no-such-product" not in body["error"], body
                answers[user] = body
            assert len({repr(b) for b in answers.values()}) == 1, answers
            # Not staff: the same 403 for a real product and a missing one.
            real = _waste(box, user="cust", mode="count", product_id="soup", quantity="1")
            missing = _waste(box, user="cust", mode="count", product_id="no-such-product",
                             quantity="1")
            assert real[0] == 403 and real == missing, (enforce, real, missing)
            assert _snapshot(box) == before
            # A deny rule naming the cashier for one product wins, and reads
            # as a missing product.
            policy = object_permission_store.load_policy(box.data_dir)
            hidden = object_permissions.rule_from_dict(
                {"effect": "deny", "principal": "role:cashier", "actions": ["read"],
                 "collection": "products", "row_filter": {"id": "tea"},
                 "reason": "a product the till does not touch"})
            object_permission_store.save_policy(
                dataclasses.replace(policy, rules=policy.rules + (hidden,)), box.data_dir)
            assert _waste(box, mode="count", product_id="tea", quantity="1") == (
                404, answers["cara"])
            assert _snapshot(box) == before
            assert _waste(box, user="lee", mode="count", product_id="tea", quantity="1")[0] == 200
