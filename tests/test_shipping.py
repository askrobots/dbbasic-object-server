"""Shipments: the document that says what physically moved.

The properties worth holding here are the ones a shop discovers the hard
way. You cannot ship more than was ordered, and being told so is only
useful if the refusal carries the numbers. Two shipments against one order
derive partial then shipped, each exactly once, without anybody typing a
status. A replayed event moves no stock twice, because events ARE replayed
(object_change_dispatch promises at-least-once). A packing slip carries no
prices, ever, which is what makes every parcel gift-safe with no flag to
forget. And the zero-touch shop keeps working: payment still ships the
order and still moves the stock -- it just travels through the shipment
noun now.
"""

import pathlib
import re
import shutil
import sys

import pytest

from conftest import stage_collection

import object_execution
import object_ids
import object_records
import python_object_runtime

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
SHIPPING_OBJECTS = PACKAGES / "app-shipping" / "objects"
SHOP_OBJECTS = PACKAGES / "app-shop" / "objects"
RUNTIME = python_object_runtime.PythonObjectRuntime()

TOKEN = "sess-ship-1"


def setup_env(tmp_path, monkeypatch, *, settings=()):
    """A data dir with every collection this slice touches, and ONE object
    root holding both packages' objects.

    The merged root is not a convenience: it is what an installed server
    actually looks like (every package installs into the same objects
    directory), and it is the only way an object that calls a sibling by id
    -- system_shop_fulfillment reaching action_create_shipment -- resolves
    the way it will in production.
    """
    data_dir = tmp_path / "data"
    for pkg, name in (("app-shipping", "shipments"),
                      ("app-shipping", "shipment_lines"),
                      ("app-shop", "carts"), ("app-shop", "cart_items"),
                      ("app-catalog", "products"), ("app-catalog", "locations"),
                      ("app-catalog", "stock_moves"),
                      ("app-orders", "orders"), ("app-orders", "order_lines"),
                      ("app-invoices", "invoices"), ("app-invoices", "invoice_lines"),
                      ("app-payments", "payments")):
        stage_collection(data_dir, pkg, name)
    rows = "".join(f"s{i}\t{k}\t{v}\t\n" for i, (k, v) in enumerate(settings))
    stage_collection(data_dir, "app-settings", "app_settings", rows=rows)

    objects_root = tmp_path / "objects"
    for source in (SHIPPING_OBJECTS, SHOP_OBJECTS):
        shutil.copytree(source, objects_root, dirs_exist_ok=True)

    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_root))
    return data_dir, objects_root


def run(objects_root, object_id, method, payload):
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            object_id, method=method, payload=payload),
        roots=[objects_root]).result


# --- fixtures shaped like a real shop -----------------------------------------

def product(data_dir, product_id, name, cents=1200):
    return object_records.create_collection_record(
        "products",
        {"id": product_id, "name": name, "sku": product_id.upper(),
         "product_type": "physical", "price_cents": str(cents),
         "currency": "USD", "is_active": "true", "owner_id": "shop"},
        base_dir=data_dir)


def location(data_dir, location_id, name, kind="warehouse"):
    return object_records.create_collection_record(
        "locations",
        {"id": location_id, "name": name, "location_type": kind, "owner_id": "shop"},
        base_dir=data_dir)


def order(data_dir, order_id="ord-1", *, status="confirmed", number="SO-0001",
          owner="shop", **fields):
    record = {"id": order_id, "doc_type": "sale", "number": number,
              "customer_name": "Ada Lovelace",
              "customer_email": "ada@example.test", "currency": "USD",
              "status": "draft", "order_date": "2026-07-01", "owner_id": owner}
    record.update({k: str(v) for k, v in fields.items()})
    created = object_records.create_collection_record("orders", record,
                                                      base_dir=data_dir)
    if status != "draft":
        # Through the ladder, the way a human would: draft is where every
        # order starts.
        object_records.update_collection_record(
            "orders", order_id, {"status": "confirmed"},
            base_dir=data_dir, actor="test")
        if status != "confirmed":
            object_records.update_collection_record(
                "orders", order_id, {"status": status},
                base_dir=data_dir, actor="test")
        created = object_records.get_collection_record("orders", order_id,
                                                       base_dir=data_dir)
    return created


def order_line(data_dir, line_id, order_id="ord-1", *, product_id="p1",
               description="Enamel Mug", quantity="3", cents=1200):
    return object_records.create_collection_record(
        "order_lines",
        {"id": line_id, "order_id": order_id, "product_id": product_id,
         "description": description, "quantity": str(quantity),
         "unit_price_cents": str(cents),
         "line_total_cents": str(int(float(quantity) * cents)),
         "owner_id": "shop"},
        base_dir=data_dir)


def stock_in(data_dir, product_id, quantity, *, to="loc-shelf"):
    return object_records.create_collection_record(
        "stock_moves",
        {"id": object_ids.new_uuid4(), "product_id": product_id,
         "to_location_id": to, "quantity": str(quantity), "reason": "purchase",
         "occurred_at": "2026-06-01", "owner_id": "shop"},
        base_dir=data_dir)


def shipments(data_dir):
    return object_records.read_collection_records("shipments", base_dir=data_dir)


def shipment_lines(data_dir):
    return object_records.read_collection_records("shipment_lines",
                                                  base_dir=data_dir)


def sales(data_dir):
    return [move for move in object_records.read_collection_records(
        "stock_moves", base_dir=data_dir) if move["reason"] == "sale"]


def order_status(data_dir, order_id="ord-1"):
    return object_records.get_collection_record("orders", order_id,
                                                base_dir=data_dir)["status"]


def create_shipment(objects_root, **payload):
    """As the shop that owns the order: the action refuses anybody the
    permission engine would not let update it."""
    payload.setdefault("_identity", {"user_id": "shop"})
    return run(objects_root, "action_create_shipment", "POST", payload)


def hook(objects_root, record, action="create"):
    return run(objects_root, "hook_shipment_lines", "BEFORE_WRITE",
               {"action": action, "collection": "shipment_lines", "record": record})


def fulfil_shipment(objects_root, shipment_id, *, today=None):
    """The dispatcher's own payload shape: EVENT verb, record_id, raw action.

    `today` is the same optional stamp every other pass in this house takes
    -- the handler dates the handover with it, so a test can put parcels on
    a named day instead of on whatever day it is being run.
    """
    payload = {"event": "shipments.record.updated", "collection": "shipments",
               "record_id": shipment_id, "action": "update"}
    if today:
        payload["today"] = today
    return run(objects_root, "system_order_fulfillment", "EVENT", payload)


def ship(data_dir, objects_root, shipment_id, *, today=None):
    """Take a shipment out of the door the way a packer would, then let the
    handler react to it."""
    for status in ("packed", "shipped"):
        object_records.update_collection_record(
            "shipments", shipment_id, {"status": status},
            base_dir=data_dir, actor="test")
    return fulfil_shipment(objects_root, shipment_id, today=today)


def stocked_shop(tmp_path, monkeypatch, *, quantity="3", auto=None,
                 status="confirmed"):
    settings = [("shop.stock_location", "loc-shelf"),
                ("shop.customer_location", "loc-customer")]
    if auto is not None:
        settings.append(("shop.auto_fulfill", auto))
    data_dir, objects_root = setup_env(tmp_path, monkeypatch, settings=settings)
    location(data_dir, "loc-shelf", "Shelf")
    location(data_dir, "loc-customer", "Customers", kind="customer")
    product(data_dir, "p1", "Enamel Mug")
    stock_in(data_dir, "p1", 20)
    order(data_dir, status=status)
    order_line(data_dir, "line-1", quantity=quantity)
    return data_dir, objects_root


# --- the gate ------------------------------------------------------------------

def test_over_shipping_is_refused_with_all_three_numbers(tmp_path, monkeypatch):
    """"No" is not an answer a packer can act on. Which of the two shipments
    is wrong is only knowable from the numbers."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    first = create_shipment(objects_root, order_id="ord-1",
                            lines=[{"order_line_id": "line-1", "quantity": "2"}])
    assert first["ok"]

    refused = hook(objects_root, {"id": object_ids.new_uuid4(),
                                  "shipment_id": first["shipment_id"],
                                  "order_line_id": "line-1", "quantity": "2"})
    assert refused["status"] == 409
    assert "ordered 3" in refused["error"]
    assert "already on shipments 2" in refused["error"]
    assert "would make 4" in refused["error"]


def test_the_action_reports_over_shipping_before_writing_anything(
        tmp_path, monkeypatch):
    """The hook guards the generic write path; the action has to guard its
    own, because trusted server-side writes bypass hooks by design."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    create_shipment(objects_root, order_id="ord-1",
                    lines=[{"order_line_id": "line-1", "quantity": "2"}])

    refused = create_shipment(objects_root, order_id="ord-1",
                              lines=[{"order_line_id": "line-1", "quantity": "2"}])
    assert refused["status"] == 409
    assert refused["over_ship"][0] == {
        "order_line_id": "line-1", "description": "Enamel Mug",
        "ordered": "3", "already_on_shipments": "2", "asked_for": "2",
        "would_make": "4"}
    assert len(shipments(data_dir)) == 1        # nothing half-written


def test_a_shipped_shipment_refuses_new_lines(tmp_path, monkeypatch):
    """A manifest is settled once it leaves the dock: a forgotten item is a
    NEW shipment, not a rewrite of what the courier already took."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1",
                              lines=[{"order_line_id": "line-1", "quantity": "1"}])
    ship(data_dir, objects_root, created["shipment_id"])

    refused = hook(objects_root, {"id": object_ids.new_uuid4(),
                                  "shipment_id": created["shipment_id"],
                                  "order_line_id": "line-1", "quantity": "1"})
    assert refused["status"] == 409
    assert "already shipped" in refused["error"]


def test_a_shipment_line_must_ship_something(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1",
                              lines=[{"order_line_id": "line-1", "quantity": "1"}])
    # The schema's `exclusive_min: 0` on quantity (no longer the hook's), so
    # the action and an import meet it as well as the HTTP write path.
    for quantity in ("0", "-1"):
        with pytest.raises(object_records.InvalidRecordPayloadError):
            object_records.create_collection_record(
                "shipment_lines",
                {"id": object_ids.new_uuid4(), "shipment_id": created["shipment_id"],
                 "order_line_id": "line-1", "quantity": quantity},
                base_dir=data_dir)
    line_id = object_records.read_collection_records("shipment_lines", base_dir=data_dir)[0]["id"]
    for quantity in ("0", ""):
        with pytest.raises(object_records.InvalidRecordPayloadError):
            object_records.update_collection_record(
                "shipment_lines", line_id, {"quantity": quantity}, base_dir=data_dir)
    with pytest.raises(object_records.InvalidRecordPayloadError,
                       match="'quantity' must be greater than 0"):
        object_records.create_collection_record(
            "shipment_lines",
            {"id": object_ids.new_uuid4(), "shipment_id": created["shipment_id"],
             "order_line_id": "line-1", "quantity": "0"},
            base_dir=data_dir)
    assert len(object_records.read_collection_records(
        "shipment_lines", base_dir=data_dir)) == 1


def test_lines_of_a_lost_shipment_do_not_consume_the_order(tmp_path, monkeypatch):
    """The goods never arrived, so the order still owes them -- being refused
    for re-sending a lost parcel would be the paperwork punishing the shop
    for doing the right thing."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    ship(data_dir, objects_root, created["shipment_id"])
    object_records.update_collection_record(
        "shipments", created["shipment_id"], {"status": "lost"},
        base_dir=data_dir, actor="test")

    again = create_shipment(objects_root, order_id="ord-1")
    assert again["ok"] and again["lines"] == 1
    assert again["shipment_lines"][0]["quantity"] == "3"


# --- partial fulfillment is a count, not a flag ---------------------------------

def test_two_shipments_derive_partial_then_shipped_exactly_once_each(
        tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)

    first = create_shipment(objects_root, order_id="ord-1",
                            lines=[{"order_line_id": "line-1", "quantity": "2"}])
    result = ship(data_dir, objects_root, first["shipment_id"])
    assert result["order_status"] == "partial"
    assert order_status(data_dir) == "partial"
    assert result["moved"] == 1

    second = create_shipment(objects_root, order_id="ord-1")
    assert second["shipment_lines"][0]["quantity"] == "1"   # the remainder
    result = ship(data_dir, objects_root, second["shipment_id"])
    assert result["order_status"] == "shipped"
    assert order_status(data_dir) == "shipped"

    assert len(sales(data_dir)) == 2
    assert sorted(move["quantity"] for move in sales(data_dir)) == ["1", "2"]


def test_a_replayed_shipped_event_moves_nothing_twice(tmp_path, monkeypatch):
    """Events are replayed by design -- the change dispatcher promises
    at-least-once. The per-line provenance marker is what makes that safe."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    first = ship(data_dir, objects_root, created["shipment_id"])
    assert first["moved"] == 1

    again = fulfil_shipment(objects_root, created["shipment_id"])
    assert again["moved"] == 0
    assert len(sales(data_dir)) == 1
    marker = f"shipments/{created['shipment_id']}:line/"
    assert marker in sales(data_dir)[0]["reference"]


def test_every_shipment_delivered_makes_the_order_delivered(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    ship(data_dir, objects_root, created["shipment_id"])
    object_records.update_collection_record(
        "shipments", created["shipment_id"], {"status": "delivered"},
        base_dir=data_dir, actor="test")

    result = fulfil_shipment(objects_root, created["shipment_id"])
    assert result["order_status"] == "delivered"
    assert len(sales(data_dir)) == 1            # delivery moves nothing new


def test_a_cancelled_order_is_never_touched_by_fulfillment(tmp_path, monkeypatch):
    """Fulfillment must not resurrect an order somebody called off -- a
    parcel sent against it is a mistake to reverse, not a status to derive."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    object_records.update_collection_record(
        "orders", "ord-1", {"status": "cancelled"}, base_dir=data_dir, actor="test")

    result = ship(data_dir, objects_root, created["shipment_id"])
    assert result["skipped"] == "order is cancelled"
    assert sales(data_dir) == []
    assert order_status(data_dir) == "cancelled"


def test_a_missing_stock_location_still_lets_the_parcel_go(tmp_path, monkeypatch):
    data_dir, objects_root = setup_env(tmp_path, monkeypatch)
    product(data_dir, "p1", "Enamel Mug")
    order(data_dir)
    order_line(data_dir, "line-1")

    created = create_shipment(objects_root, order_id="ord-1")
    result = ship(data_dir, objects_root, created["shipment_id"])
    assert result["moved"] == 0
    assert "shop.stock_location" in result["warning"]
    assert result["order_status"] == "shipped"   # the box still went out


def test_a_sale_whose_average_cost_cannot_be_read_ships_uncosted_and_says_so(
        tmp_path, monkeypatch):
    """The goods were bought at 800; the product's typed-in standard cost is
    500. With the locations unreadable the average cannot be computed, and
    the handler stamped the sale at 500 -- a planning figure written down
    as the cost of goods for good, with nothing to show it was a guess
    (hook_stock_moves refuses exactly this; a reaction cannot refuse a
    parcel that has left). Now the parcel still ships and the move is still
    written, but with no cost, a marker in its reference, and a warning in
    the handler's result: an honest gap somebody can find and book, rather
    than a wrong number nobody will look at again."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "products", "p1", {"cost_cents": "500"}, base_dir=data_dir, actor="test")
    object_records.create_collection_record(
        "stock_moves",
        {"id": "bought", "product_id": "p1", "to_location_id": "loc-shelf",
         "quantity": "5", "unit_cost_cents": "800", "reason": "purchase",
         "occurred_at": "2026-06-02", "owner_id": "shop"},
        base_dir=data_dir)
    created = create_shipment(objects_root, order_id="ord-1")

    real = object_records.read_collection_records

    def failing(collection, *args, **kwargs):
        if collection == "locations" and sys._getframe(1).f_code.co_filename.endswith(
                "object_stock.py"):
            raise OSError("simulated: locations unreadable")
        return real(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "read_collection_records", failing)
    result = ship(data_dir, objects_root, created["shipment_id"])
    monkeypatch.setattr(object_records, "read_collection_records", real)

    assert result["moved"] == 1
    assert result["order_status"] == "shipped"        # the box still went out
    [sale] = sales(data_dir)
    assert sale["unit_cost_cents"] == ""               # not the standard 500
    assert "[uncosted: its cost could not be read]" in sale["reference"]
    assert f"shipments/{created['shipment_id']}:line/" in sale["reference"]
    assert "could not be costed" in result["warning"]
    assert sale["id"] in result["uncosted_moves"]


def test_a_sale_whose_product_cannot_be_read_is_marked_uncosted_too(tmp_path, monkeypatch):
    """No priced stock sends the cost to the product's standard cost; a
    product that cannot be READ is the same unknown as an unreadable
    average, and used to leave the move silently costless."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    real = object_records.get_collection_record

    def failing(collection, *args, **kwargs):
        if collection == "products" and sys._getframe(1).f_code.co_filename.endswith(
                "order_fulfillment.py"):
            raise OSError("simulated: products unreadable")
        return real(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "get_collection_record", failing)
    result = ship(data_dir, objects_root, created["shipment_id"])
    monkeypatch.setattr(object_records, "get_collection_record", real)

    [sale] = sales(data_dir)
    assert sale["unit_cost_cents"] == ""
    assert "[uncosted:" in sale["reference"]
    assert result["uncosted_moves"] == [sale["id"]]
    assert result["order_status"] == "shipped"


def test_a_sale_with_no_priced_stock_still_falls_back_to_the_standard_cost(
        tmp_path, monkeypatch):
    """No priced acquisitions is a known answer, not an unknown: the
    standard cost is the honest fallback there, as hook_stock_moves has it."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "products", "p1", {"cost_cents": "500"}, base_dir=data_dir, actor="test")
    created = create_shipment(objects_root, order_id="ord-1")
    result = ship(data_dir, objects_root, created["shipment_id"])
    [sale] = sales(data_dir)
    assert sale["unit_cost_cents"] == "500"
    assert "uncosted" not in sale["reference"] and "warning" not in result


@pytest.mark.parametrize("unreadable", ["stock_moves", "shipment_lines"])
def test_an_unreadable_stock_ledger_ships_without_a_move_and_says_so(
        tmp_path, monkeypatch, unreadable):
    """An installed stock_moves (or shipment_lines) that could not be read
    was taken for "stock not installed; nothing to move": the parcel left,
    the shelf never got lighter, and the result said that was expected.
    Without the ledger the per-line provenance markers cannot be checked,
    so writing a move could take the same goods off the shelf twice on a
    replay; the parcel still ships, nothing is moved, and the result says
    the stock did NOT move and why. The order keeps the status it had
    rather than being derived from lines that could not be read. Once the
    ledger reads again, the next event for the shipment moves the goods
    exactly once."""
    from test_findings_money_gates import failing_reads

    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    with failing_reads(unreadable, "order_fulfillment.py") as fired:
        result = ship(data_dir, objects_root, created["shipment_id"])
    assert fired, "the simulated failure never reached the handler"
    assert result["moved"] == 0
    assert sales(data_dir) == []
    assert unreadable in result["stock_unreadable"]
    assert "not installed" not in result.get("warning", "")
    assert "did not move" in result["warning"]
    assert object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)["status"] == "shipped"
    assert order_status(data_dir) != "processing"

    again = fulfil_shipment(objects_root, created["shipment_id"])
    assert again["moved"] == 1 and "stock_unreadable" not in again
    assert len(sales(data_dir)) == 1
    assert fulfil_shipment(objects_root, created["shipment_id"])["moved"] == 0
    assert order_status(data_dir) == "shipped"


def test_no_stock_ledger_installed_still_moves_nothing_quietly(tmp_path, monkeypatch):
    """Not installed is a fact (a shop of services has no shelf)."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    shutil.rmtree(data_dir / "collections" / "stock_moves")
    (data_dir / "schemas" / "stock_moves.json").unlink()
    result = ship(data_dir, objects_root, created["shipment_id"])
    assert result["moved"] == 0 and "stock_unreadable" not in result
    assert result["order_status"] == "shipped"


# --- creating the shipment ------------------------------------------------------

def test_the_default_shipment_is_everything_still_unshipped(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    order_line(data_dir, "line-2", product_id="p1", description="Bowl",
               quantity="1")

    created = create_shipment(objects_root, order_id="ord-1")
    assert created["lines"] == 2
    assert {line["quantity"] for line in created["shipment_lines"]} == {"3", "1"}
    assert created["status_of_shipment"] == "open"


def test_the_address_is_stamped_when_the_box_is_made(tmp_path, monkeypatch):
    """An address is what it was when the box left; re-reading the customer
    record later would rewrite where last month's parcel went."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    shipment = object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)
    assert shipment["ship_to_name"] == "Ada Lovelace"
    assert "orders/ord-1" in shipment["notes"]

    object_records.update_collection_record(
        "orders", "ord-1", {"customer_name": "Ada Byron"},
        base_dir=data_dir, actor="test")
    unchanged = object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)
    assert unchanged["ship_to_name"] == "Ada Lovelace"


def test_a_fully_shipped_order_answers_ok_with_a_note_not_an_error(
        tmp_path, monkeypatch):
    """A double click must not 500, and must not raise an empty parcel."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    first = create_shipment(objects_root, order_id="ord-1")
    ship(data_dir, objects_root, first["shipment_id"])

    again = create_shipment(objects_root, order_id="ord-1")
    assert again["ok"] is True
    assert again["shipment_id"] == ""
    assert "nothing left to ship" in again["note"]
    assert len(shipments(data_dir)) == 1


def test_a_draft_order_cannot_be_packed(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch, status="draft")
    refused = create_shipment(objects_root, order_id="ord-1")
    assert refused["status"] == 409
    assert "Commit before you pack" in refused["error"]


def test_an_unknown_order_is_a_404(tmp_path, monkeypatch):
    _, objects_root = stocked_shop(tmp_path, monkeypatch)
    assert create_shipment(objects_root, order_id="nope")["status"] == 404
    assert create_shipment(objects_root)["status"] == 400


def test_every_blocker_is_reported_at_once(tmp_path, monkeypatch):
    """Checkout-style: revealing problems one at a time is how a warehouse
    screen gets abandoned in favour of a spreadsheet."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    refused = create_shipment(
        objects_root, order_id="ord-1",
        lines=[{"order_line_id": "line-1", "quantity": "9"},
               {"order_line_id": "no-such-line", "quantity": "1"},
               {"order_line_id": "line-1", "quantity": "0"}])
    assert refused["status"] == 409
    assert refused["over_ship"] and refused["unknown_lines"] == ["no-such-line"]
    assert refused["bad_quantities"][0]["order_line_id"] == "line-1"
    assert shipments(data_dir) == []


# --- the paperwork --------------------------------------------------------------

def slip(objects_root, shipment_id, user_id="shop"):
    payload = {"shipment_id": shipment_id}
    if user_id:
        payload["_identity"] = {"user_id": user_id}
    return run(objects_root, "site_packing_slip", "GET", payload)


def test_the_packing_slip_says_what_is_in_the_box_and_never_what_it_cost(
        tmp_path, monkeypatch):
    """Pricelessness by construction is what makes every parcel gift-safe --
    a flag somebody forgets to tick is how a present arrives with the
    amount paid stapled to it."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1",
                              lines=[{"order_line_id": "line-1", "quantity": "2"}])
    body = slip(objects_root, created["shipment_id"])["body"]

    assert "Enamel Mug" in body
    assert ">2<" in body                        # the quantity cell
    assert "SO-0001" in body
    assert "Ada Lovelace" in body

    # The page prints the shipment's random uuid ("shipment 1abc...-..."); a
    # uuid is hex, so "1200" turns up in one about once in 2000 pages. Blank
    # the ids out so only the words and numbers a packer reads are checked --
    # a price in any cell would still be caught.
    visible = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                     r"[0-9a-f]{12}", "<id>", body)
    assert "<id>" in visible                    # the blanking really ran
    assert "$" not in visible
    assert "1200" not in visible and "12.00" not in visible
    assert "unit_price" not in visible and "_cents" not in visible
    assert "@media print" in body


def test_the_slip_prints_the_note_and_the_gift_message_when_they_exist(
        tmp_path, monkeypatch):
    """Read with .get: the merchandising slice that adds these two fields to
    orders has not landed, and a slip that crashed on an older order would
    be a page breaking itself while waiting for a feature."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    assert "Gift message" not in slip(objects_root, created["shipment_id"])["body"]

    object_records.update_collection_record(
        "orders", "ord-1",
        {"customer_note": "Leave with the neighbour",
         "gift_message": "Happy birthday, Ada"},
        base_dir=data_dir, actor="test")
    body = slip(objects_root, created["shipment_id"])["body"]
    assert "Leave with the neighbour" in body
    assert "Happy birthday, Ada" in body
    assert "$" not in body


def test_the_packing_slip_is_for_someone_who_may_read_the_shipment(
        tmp_path, monkeypatch):
    """The slip reads storage directly: it is the only gate in front of a
    shipment's recipient, address and its order's notes. The owner and an
    admin get it; another signed-in user and an anonymous call get the SAME
    page as a mistyped id, so a guessed id learns nothing."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    shipment_id = created["shipment_id"]
    object_records.update_collection_record(
        "orders", "ord-1", {"customer_note": "Leave with the neighbour"},
        base_dir=data_dir, actor="test")
    missing = slip(objects_root, "no-such-shipment", user_id="mallory")

    assert "Ada Lovelace" in slip(objects_root, shipment_id)["body"]
    admin = run(objects_root, "site_packing_slip", "GET",
                {"shipment_id": shipment_id,
                 "_identity": {"user_id": "ops", "roles": ["admin"]}})
    assert "Ada Lovelace" in admin["body"]

    for refused in (slip(objects_root, shipment_id, user_id="mallory"),
                    slip(objects_root, shipment_id, user_id="")):
        assert refused["status"] == 404
        assert "Ada Lovelace" not in refused["body"]
        assert "neighbour" not in refused["body"]
        assert refused["body"] == missing["body"]


def test_an_unknown_shipment_is_a_friendly_404_not_a_traceback(
        tmp_path, monkeypatch):
    _, objects_root = stocked_shop(tmp_path, monkeypatch)
    result = slip(objects_root, "no-such-shipment")
    assert result["status"] == 404
    assert result["content_type"].startswith("text/html")
    assert "Traceback" not in result["body"]


def pick_list(objects_root, user_id="shop"):
    payload = {"_identity": {"user_id": user_id}} if user_id else {}
    return run(objects_root, "site_pick_list", "GET", payload)


def test_the_pick_list_groups_two_orders_into_one_walk_to_the_shelf(
        tmp_path, monkeypatch):
    """A picker walks the room once: two orders wanting mugs is one trip
    carrying five, not two trips."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    order(data_dir, "ord-2", number="SO-0002", order_date="2026-06-20")
    order_line(data_dir, "line-2", order_id="ord-2", quantity="2")

    body = pick_list(objects_root)["body"]
    assert body.count("Enamel Mug") == 1
    assert ">5<" in body                        # 3 + 2, one row
    assert "SO-0001" in body and "SO-0002" in body
    # Oldest first: SO-0002 was placed in June, so its date leads the row.
    assert "2026-06-20" in body


def test_what_is_already_on_a_shipment_leaves_the_pick_list(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    create_shipment(objects_root, order_id="ord-1",
                    lines=[{"order_line_id": "line-1", "quantity": "2"}])
    body = pick_list(objects_root)["body"]
    assert ">1<" in body                        # only the remainder is left

    create_shipment(objects_root, order_id="ord-1")
    assert "Nothing is waiting to be picked" in pick_list(objects_root)["body"]


def test_the_pick_list_folds_only_the_orders_the_caller_may_read(
        tmp_path, monkeypatch):
    """The page reads storage directly, so it asks the permission engine
    what the orders API would answer. An order with NO owner used to be
    folded in for every signed-in account (its number and quantities on
    another person's pick list); the orders API shows it to nobody but an
    admin, and a second user's order is theirs alone."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    product(data_dir, "p2", "Secret Teapot")
    product(data_dir, "p3", "Nobody Kettle")
    order(data_dir, "ord-eve", number="SO-EVE", owner="eve")
    order_line(data_dir, "line-eve", order_id="ord-eve", product_id="p2",
               description="Secret Teapot")
    order(data_dir, "ord-nobody", number="SO-NOBODY", owner="")
    order_line(data_dir, "line-nobody", order_id="ord-nobody", product_id="p3",
               description="Nobody Kettle")

    mine = pick_list(objects_root, user_id="shop")["body"]
    assert "SO-0001" in mine and "Enamel Mug" in mine
    for hidden in ("SO-EVE", "Secret Teapot", "SO-NOBODY", "Nobody Kettle"):
        assert hidden not in mine, f"shop was shown {hidden}"

    admin = run(objects_root, "site_pick_list", "GET",
                {"_identity": {"user_id": "ops", "roles": ["admin"]}})["body"]
    for shown in ("SO-0001", "SO-EVE", "SO-NOBODY"):
        assert shown in admin


def test_the_pick_list_asks_a_stranger_to_sign_in(tmp_path, monkeypatch):
    _, objects_root = stocked_shop(tmp_path, monkeypatch)
    body = pick_list(objects_root, user_id="")["body"]
    assert "Sign in" in body
    assert "Enamel Mug" not in body


# --- the manifest: what the driver signs for ------------------------------------

def manifest(objects_root, user_id="shop", **params):
    payload = {"_identity": {"user_id": user_id}} if user_id else {}
    payload.update(params)
    return run(objects_root, "site_manifest", "GET", payload)


def hand_over(data_dir, objects_root, *, carrier, tracking, on, quantity="1"):
    """One parcel, out of the door on a named day with a named carrier."""
    created = create_shipment(objects_root, order_id="ord-1", carrier=carrier,
                              lines=[{"order_line_id": "line-1",
                                      "quantity": quantity}])
    object_records.update_collection_record(
        "shipments", created["shipment_id"], {"tracking_number": tracking},
        base_dir=data_dir, actor="test")
    ship(data_dir, objects_root, created["shipment_id"], today=on)
    return created["shipment_id"]


def test_the_handover_date_is_stamped_when_the_shipment_reaches_shipped(
        tmp_path, monkeypatch):
    """Nothing wrote shipped_on before the carrier slice needed it, so every
    shipment the shop's own automation raised had a blank one -- and a
    manifest keyed on it would have printed an empty page for a real
    morning's work."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    assert object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)["shipped_on"] == ""

    ship(data_dir, objects_root, created["shipment_id"], today="2026-07-24")
    assert object_records.get_collection_record(
        "shipments", created["shipment_id"],
        base_dir=data_dir)["shipped_on"] == "2026-07-24"


def test_a_date_somebody_typed_is_never_overwritten(tmp_path, monkeypatch):
    """An operator backdating a parcel knows something the handler does
    not."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1")
    object_records.update_collection_record(
        "shipments", created["shipment_id"], {"shipped_on": "2026-07-01"},
        base_dir=data_dir, actor="operator")

    ship(data_dir, objects_root, created["shipment_id"], today="2026-07-24")
    assert object_records.get_collection_record(
        "shipments", created["shipment_id"],
        base_dir=data_dir)["shipped_on"] == "2026-07-01"


def test_the_manifest_lists_one_day_for_one_carrier_and_nothing_else(
        tmp_path, monkeypatch):
    """A driver signs for the pile in front of them: yesterday's parcels and
    the other carrier's parcels are not that pile."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    hand_over(data_dir, objects_root, carrier="Van Lines", tracking="TRK-A",
              on="2026-07-24")
    hand_over(data_dir, objects_root, carrier="Post Office", tracking="TRK-B",
              on="2026-07-24")
    hand_over(data_dir, objects_root, carrier="Van Lines", tracking="TRK-C",
              on="2026-07-23")

    body = manifest(objects_root, date="2026-07-24", carrier="Van Lines")["body"]
    assert "TRK-A" in body
    assert "TRK-B" not in body and "TRK-C" not in body
    assert "1 parcel" in body
    assert "SO-0001" in body and "Ada Lovelace" in body and "ground" in body


def test_the_manifest_lists_only_the_shipments_the_caller_may_read(
        tmp_path, monkeypatch):
    """The page reads storage directly, so it asks the permission engine
    what the shipments API would answer. A shipment with NO owner used to be
    listed for every signed-in account (recipient, tracking number); the API
    shows it to nobody but an admin, and a second user's shipment is theirs."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    mine = hand_over(data_dir, objects_root, carrier="Van Lines",
                     tracking="TRK-MINE", on="2026-07-24")
    for tracking, owner in (("TRK-EVES", "eve"), ("TRK-NOBODY", "")):
        shipment = hand_over(data_dir, objects_root, carrier="Van Lines",
                             tracking=tracking, on="2026-07-24")
        object_records.update_collection_record(
            "shipments", shipment, {"owner_id": owner},
            base_dir=data_dir, actor="test")

    body = manifest(objects_root, date="2026-07-24")["body"]
    assert "TRK-MINE" in body
    assert "TRK-EVES" not in body and "TRK-NOBODY" not in body
    assert "1 parcel" in body

    admin = run(objects_root, "site_manifest", "GET",
                {"date": "2026-07-24",
                 "_identity": {"user_id": "ops", "roles": ["admin"]}})["body"]
    for shown in ("TRK-MINE", "TRK-EVES", "TRK-NOBODY"):
        assert shown in admin


def test_a_parcel_still_on_the_bench_is_on_no_manifest(tmp_path, monkeypatch):
    """A manifest joins at `shipped`, which is when the handover date is
    stamped: a packed box nobody has handed over has been handed to
    nobody."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    created = create_shipment(objects_root, order_id="ord-1", carrier="Van Lines")
    object_records.update_collection_record(
        "shipments", created["shipment_id"], {"tracking_number": "TRK-BENCH"},
        base_dir=data_dir, actor="test")

    body = manifest(objects_root, date="2026-07-24")["body"]
    assert "TRK-BENCH" not in body
    assert "Nothing was handed over" in body


def test_each_carrier_gets_its_own_pile_and_its_own_signature(
        tmp_path, monkeypatch):
    """Two carriers collecting from one dock take two piles, and one list
    mixing them is a list neither driver can sign."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    hand_over(data_dir, objects_root, carrier="Van Lines", tracking="TRK-A",
              on="2026-07-24")
    hand_over(data_dir, objects_root, carrier="Post Office", tracking="TRK-B",
              on="2026-07-24")

    body = manifest(objects_root, date="2026-07-24")["body"]
    assert "Van Lines" in body and "Post Office" in body
    assert body.count("Signature") == 2
    assert "2 carriers" in body and "2 parcels" in body


def test_the_manifest_prints_and_never_says_what_anything_cost(
        tmp_path, monkeypatch):
    """This document goes to a third party. A carrier who can read the value
    of every parcel in the van has been handed a theft list."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    hand_over(data_dir, objects_root, carrier="Van Lines", tracking="TRK-A",
              on="2026-07-24")

    body = manifest(objects_root, date="2026-07-24")["body"]
    assert "$" not in body
    assert "1200" not in body and "12.00" not in body
    assert "_cents" not in body
    assert "@media print" in body
    # A fold, not a form: nothing on the page changes anything.
    assert "<form" not in body and "<button" not in body
    # No weight column, because no row carries a weight -- shipments
    # declares no such field, and a column of blanks on a signed document is
    # worse than no column.
    assert "Weight" not in body


def test_the_manifest_asks_a_stranger_to_sign_in(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch)
    hand_over(data_dir, objects_root, carrier="Van Lines", tracking="TRK-A",
              on="2026-07-24")

    body = manifest(objects_root, user_id="", date="2026-07-24")["body"]
    assert "Sign in" in body
    assert "TRK-A" not in body


def test_a_date_nobody_can_read_prints_today_and_says_so(tmp_path, monkeypatch):
    """Somebody is standing at a dock holding parcels; the page's job is to
    print."""
    _, objects_root = stocked_shop(tmp_path, monkeypatch)
    body = manifest(objects_root, date="last tuesday")["body"]
    assert "not a date this page can read" in body
    assert "Traceback" not in body


# --- the shop's zero-touch path, through the new noun ---------------------------

def paid_web_order(data_dir, objects_root):
    """An order paid for the way app-shop's checkout leaves it: an invoice
    the order points at, and a received payment against that invoice."""
    object_records.create_collection_record(
        "invoices",
        {"id": "inv-1", "number": "SO-0001", "customer_name": "Ada Lovelace",
         "customer_email": "ada@example.test", "status": "sent",
         "issue_date": "2026-07-01", "due_date": "2026-07-15",
         "subtotal_cents": "3600", "total_cents": "3600", "owner_id": "shop"},
        base_dir=data_dir)
    object_records.update_collection_record(
        "orders", "ord-1", {"invoice_id": "inv-1"},
        base_dir=data_dir, actor="test")
    return object_records.create_collection_record(
        "payments",
        {"id": object_ids.new_uuid4(), "invoice_id": "inv-1",
         "amount_cents": "3600", "method": "card", "received_on": "2026-07-02",
         "status": "received", "owner_id": "shop"},
        base_dir=data_dir)


def fulfil_payment(objects_root, payment):
    return run(objects_root, "system_shop_fulfillment", "EVENT",
               {"collection": "payments", "record": payment})


def test_auto_fulfill_ships_the_whole_order_and_moves_the_stock(
        tmp_path, monkeypatch):
    """The proven chain, unchanged from a shopper's point of view -- there
    is simply a document now saying what went out."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch, status="draft")
    payment = paid_web_order(data_dir, objects_root)

    result = fulfil_payment(objects_root, payment)
    assert result["confirmed"] and result["shipped"] is True
    assert result["moved"] == 1

    shipment = shipments(data_dir)[0]
    assert shipment["status"] == "shipped"
    assert shipment["order_id"] == "ord-1"
    assert len(shipment_lines(data_dir)) == 1
    assert sales(data_dir)[0]["quantity"] == "3"
    assert sales(data_dir)[0]["from_location_id"] == "loc-shelf"
    assert order_status(data_dir) == "shipped"


def test_auto_fulfill_off_confirms_the_order_and_ships_nothing(
        tmp_path, monkeypatch):
    """A shop with a packing bench: the order lands on the pick list and a
    human decides what goes in which box."""
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch, auto="false",
                                          status="draft")
    payment = paid_web_order(data_dir, objects_root)

    result = fulfil_payment(objects_root, payment)
    assert result["confirmed"] and result["shipped"] is False
    assert "auto_fulfill is off" in result["note"]
    assert shipments(data_dir) == [] and sales(data_dir) == []
    assert order_status(data_dir) == "confirmed"
    assert "Enamel Mug" in pick_list(objects_root)["body"]


def test_a_replayed_payment_raises_no_second_parcel(tmp_path, monkeypatch):
    data_dir, objects_root = stocked_shop(tmp_path, monkeypatch, status="draft")
    payment = paid_web_order(data_dir, objects_root)
    fulfil_payment(objects_root, payment)

    again = fulfil_payment(objects_root, payment)
    assert again["skipped"] == "order already shipped"
    assert len(shipments(data_dir)) == 1
    assert len(sales(data_dir)) == 1
