"""The owner's money-rule decisions B3 (AskRobots d866c4c2, accepted 2026-12-06).

- B3a. A machine-raised time-and-materials invoice is owned by the CUSTOMER
  it bills (own-row rules are how a customer sees their invoice); the
  manager who raised it is recorded in raised_by; customer_id must be a
  contact the caller may read, and one resolving to the caller is refused.
- B3b. A cashier takes payments and same-sale corrections only; voids of any
  other sale, refunds and credits need role:manager. A SAME-SALE correction
  is a void of an item on a sale with nothing received that was rung up
  today (object_corrections.same_sale). With enforcement off the counter
  behaves exactly as before (the threshold and approvals).
- B3c. witnessed_by is the id of another active user, never free text; a
  count stored before that rule is read as unchecked, never rewritten.
- resolve_dispute credits only the disputed customer's wallet, for an
  admin too.

Each test says which change it pins; the compatibility tests are for rows
stored before the change.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

import object_corrections
import object_identity
import object_records

from corner_cup_helpers import (  # noqa: F401
    _cafe_box,
    _correct,
    _get,
    _line_of,
    _paid_sale,
    _rows,
    _sell,
    _void,
    cafe,
)
from test_findings_access_control import _json, _text, make_site  # noqa: F401


# --- B3b: the definition -------------------------------------------------------------

def test_same_sale_is_unpaid_and_rung_up_today():
    today = "2026-12-06"
    assert object_corrections.same_sale({"order_date": today}, today=today, received=0)
    assert object_corrections.same_sale({"created_at": f"{today}T09:00:00Z"},
                                        today=today, received=0)
    # Paid, another day's, or undated: not the sale in hand.
    assert not object_corrections.same_sale({"order_date": today}, today=today, received=1)
    assert not object_corrections.same_sale({"order_date": "2026-12-05"}, today=today, received=0)
    assert not object_corrections.same_sale({}, today=today, received=0)
    assert not object_corrections.same_sale(None, today=today, received=0)


# --- B3b: cashier and manager at the counter ------------------------------------------

def _yesterdays(box, sale):
    """Make a sale look rung up yesterday (a tab left open), as stored."""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    object_records.update_collection_record(
        "orders", sale["order_id"],
        {"order_date": yesterday, "created_at": f"{yesterday}T09:00:00Z"},
        base_dir=box.data_dir, actor="test", preserve_read_only=True)


def _money_rows(box):
    return {name: len(_rows(box, name)) for name in ("refunds", "invoice_credits", "payments")}


def test_a_cashier_takes_a_payment(cafe):
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "cash"})
    assert status == 200, body
    assert _get(cafe, "payments", body["payment_id"])["amount_cents"] == "650"


def test_a_cashier_makes_a_same_sale_correction(cafe):
    """Today's unpaid sale: the cashier voids the item alone, credit note and all."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 200, body
    assert body["credited_cents"] == 300 and len(_rows(cafe, "invoice_credits")) == 1


def test_a_cashier_is_refused_a_void_of_a_sale_that_is_not_the_one_in_hand(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    _yesterdays(cafe, sale)
    before = _money_rows(cafe)
    tea = _line_of(cafe, sale, "tea")
    status, body = _void(cafe, tea["id"])
    assert status == 403 and body["manager_required"] is True, body
    assert _money_rows(cafe) == before
    assert not _get(cafe, "order_lines", tea["id"]).get("voided_at")


@pytest.mark.parametrize("settle", ["refund", "credit_note"])
def test_a_cashier_is_refused_a_refund_or_a_credit_even_under_the_threshold(cafe, settle):
    from corner_cup_helpers import _setting
    _setting(cafe, "counter.refund_approval_threshold_cents", "100000")
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    before = _money_rows(cafe)
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], settle=settle,
                            reason_code="quality")
    assert status == 403 and body["manager_required"] is True, body
    assert _money_rows(cafe) == before
    assert not [i for i in _rows(cafe, "invoices") if i.get("doc_type") == "credit_note"]


@pytest.mark.parametrize("user", ["lee"])
def test_a_shift_lead_gives_no_money_back_either(cafe, user):
    sale = _paid_sale(cafe, ("soup", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user=user)
    assert status == 403 and body["manager_required"] is True, body


@pytest.mark.parametrize("user", ["mo", "own"])
def test_a_manager_and_the_owner_do_all_of_it(cafe, user):
    """Payment, same-sale void, void of another day's sale, refund, credit note."""
    today = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, today, "tea")["id"], user=user)
    assert status == 200, body
    old = _sell(cafe, ("soup", "1"), ("tea", "1"))
    _yesterdays(cafe, old)
    status, body = _void(cafe, _line_of(cafe, old, "tea")["id"], user=user)
    assert status == 200, body
    sale = _sell(cafe, ("soup", "1"), ("tea", "2"))
    status, body = cafe.call(user, "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "cash"})
    assert status == 200, body
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user=user)
    assert status == 200 and body["refund_id"], body
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], user=user,
                            settle="credit_note", reason_code="quality")
    assert status == 200 and body["credit_note_id"], body


def test_unenforced_the_cashier_voids_and_refunds_as_before():
    """Enforcement off: the permission decision changes nothing."""
    from corner_cup_helpers import _setting
    with _cafe_box(enforce=False) as box:
        _setting(box, "counter.refund_approval_threshold_cents", "1000")
        old = _sell(box, ("soup", "1"), ("tea", "1"))
        _yesterdays(box, old)
        status, body = _void(box, _line_of(box, old, "tea")["id"])
        assert status == 200, body
        sale = _paid_sale(box, ("soup", "1"))
        status, body = _correct(box, _line_of(box, sale, "soup")["id"])
        assert status == 200 and body["refund_id"], body


# --- B3a: a T&M invoice is the customer's ----------------------------------------------

def _tm(make_site, *, contact_email="ap@acme.example"):
    site = make_site("app-invoices", "app-timers", "app-projects", "app-contacts")
    users = {"boss": site.user("boss", roles=["manager"]), "dana": site.user("dana")}
    object_identity.create_user({"user_id": "acme", "email": "ap@acme.example",
                                 "status": "active"}, base_dir=site.data)
    session = object_identity.create_session({"user_id": "acme"}, base_dir=site.data)
    users["acme"] = [("authorization", f"Bearer {session['token']}")]
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    site.create("contacts", {"id": "c-acme", "first_name": "Acme", "owner_id": "boss",
                             "email": contact_email})
    site.create("contacts", {"id": "c-dana", "first_name": "Dana", "owner_id": "dana",
                             "email": "ap@acme.example"})
    site.create("time_logs", {"id": "t1", "project_id": "proj-acme",
                              "started_at": "2026-06-15T09:00:00Z",
                              "ended_at": "2026-06-15T10:00:00Z", "is_running": "false",
                              "billable": "true", "status": "approved",
                              "duration_seconds": "3600", "hourly_rate_cents": "15000",
                              "amount_cents": "15000", "owner_id": "dana"})
    return site, users


def _bill(site, headers, **fields):
    return site.execute("action_generate_tm_invoice",
                        {"project_id": "proj-acme", "through_date": "2026-06-30", **fields},
                        headers)


def test_a_tm_invoice_is_owned_by_the_customer_who_sees_it_and_names_who_raised_it(make_site):
    site, users = _tm(make_site)
    response = _bill(site, users["boss"], customer_id="c-acme")
    assert response.status == 200, _text(response)
    (invoice,) = site.rows("invoices")
    assert (invoice["owner_id"], invoice["raised_by"]) == ("acme", "boss")
    (line,) = site.rows("invoice_lines")
    assert line["owner_id"] == "acme"
    # The customer reads their invoice and its line through the own-row rules.
    for path in (f"/collections/invoices/records/{invoice['id']}",
                 f"/collections/invoice_lines/records/{line['id']}"):
        assert site.call(path, headers=users["acme"]).status == 200, path
    listing = site.call("/collections/invoices/records", headers=users["acme"])
    assert listing.status == 200 and invoice["id"] in listing.body.decode()
    # The employee whose hours were billed does not.
    assert site.call(f"/collections/invoices/records/{invoice['id']}",
                     headers=users["dana"]).status in (403, 404)


def test_raised_by_cannot_be_written_through_the_record_api(make_site):
    site, users = _tm(make_site)
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    site.call(f"/collections/invoices/records/{invoice['id']}", method="PUT",
              headers=users["boss"], payload={"raised_by": "dana"})
    assert site.row("invoices", invoice["id"])["raised_by"] == "boss"


def test_a_wrong_customer_id_is_refused_and_nothing_is_billed(make_site):
    site, users = _tm(make_site)
    for customer_id in ("c-dana", "c-nobody"):        # hidden from boss, and missing
        response = _bill(site, users["boss"], customer_id=customer_id)
        assert response.status == 400, _text(response)
        assert "customer_id" in _json(response)["error"]
    assert site.rows("invoices") == []
    assert site.row("time_logs", "t1")["status"] == "approved"


def test_a_contact_that_resolves_to_the_raiser_is_refused(make_site):
    site, users = _tm(make_site)
    object_identity.create_user({"user_id": "mgr2", "email": "me@shop.example",
                                 "roles": ["manager"], "status": "active"}, base_dir=site.data)
    session = object_identity.create_session({"user_id": "mgr2"}, base_dir=site.data)
    me = [("authorization", f"Bearer {session['token']}")]
    site.create("contacts", {"id": "c-me", "first_name": "Me", "owner_id": "mgr2",
                             "email": "me@shop.example"})
    response = _bill(site, me, customer_id="c-me")
    assert response.status == 403 and _json(response)["field"] == "customer_id", _text(response)
    assert site.rows("invoices") == []


def test_a_manager_cannot_name_an_owner_other_than_the_customer(make_site):
    site, users = _tm(make_site)
    response = _bill(site, users["boss"], customer_id="c-acme", owner_id="boss")
    assert response.status == 403 and _json(response)["field"] == "owner_id", _text(response)
    assert site.rows("invoices") == []


def test_a_customer_with_no_account_gives_an_invoice_nobody_owns(make_site):
    site, users = _tm(make_site, contact_email="nobody@client.example")
    response = _bill(site, users["boss"], customer_id="c-acme")
    assert response.status == 200, _text(response)
    (invoice,) = site.rows("invoices")
    assert (invoice["owner_id"], invoice["raised_by"]) == ("", "boss")
    assert "owner_note" in _json(response)
    # Staff still reach it by role, and the raiser may mint its pay link.
    assert site.call(f"/collections/invoices/records/{invoice['id']}",
                     headers=users["boss"]).status == 200
    response = site.execute("action_regenerate_portal_link", {"invoice_id": invoice["id"]},
                            users["boss"])
    assert response.status == 200, _text(response)


def test_an_old_tm_invoice_keeps_the_owner_it_was_raised_with(make_site):
    """Compatibility: an invoice stored before app-invoices 0.25.0 is not
    rewritten; it reads raised_by empty and its owner still reaches it."""
    site, users = _tm(make_site)
    site.create("invoices", {"id": "inv-old", "number": "TM-old", "customer_name": "Acme",
                             "customer_id": "c-acme", "status": "sent", "owner_id": "boss",
                             "notes": "Generated by action_generate_tm_invoice [time_logs:x]"})
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    old = site.row("invoices", "inv-old")
    assert old["owner_id"] == "boss" and not old.get("raised_by")
    assert site.call("/collections/invoices/records/inv-old", headers=users["boss"]).status == 200
    response = site.execute("action_regenerate_portal_link", {"invoice_id": "inv-old"},
                            users["boss"])
    assert response.status == 200, _text(response)


# --- B3c: the witness is another signed-in user ---------------------------------------

from test_cash_counts import (TILL, add_user, book_cash, count, counts,  # noqa: E402
                              make_till, setup_env)


@pytest.fixture
def till(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    make_till(data_dir, requires_witness=True)
    book_cash(data_dir, 20000)
    add_user(data_dir, "dan", display_name="Dan Counter", email="dan@example.test")
    add_user(data_dir, "pat", display_name="Pat Witness")
    return data_dir


@pytest.mark.parametrize("witness", ["dan", "nobody", "Pat Witness", "pat from the bar"])
def test_witnessed_by_is_refused_as_self_unknown_or_free_text(till, witness):
    result = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": witness})
    assert result["status"] == 409, result
    assert counts(till) == []


def test_an_old_free_text_witness_reads_unchecked_and_cannot_be_confirmed(till):
    """Compatibility: a count stored before witnesses were checked keeps its
    typed name; it reads unchecked, never confirmed, and is not rewritten,
    even when the typed text happens to be a user's id."""
    from test_cash_count_witness import confirm
    old = object_records.create_collection_record(
        "value_account_counts",
        {"value_account_id": TILL, "counted_on": "2026-01-31", "counted_minor": "20000",
         "counted_by": "dan", "witnessed_by": "pat", "owner_id": "dan"},
        base_dir=till, actor="old", preserve_read_only=True)
    from importlib import util
    import pathlib
    spec = util.spec_from_file_location(
        "record_count_b3", pathlib.Path(__file__).resolve().parents[1]
        / "packages" / "app-banking" / "objects" / "action" / "record_count.py")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.witness_status(old) == "unchecked"
    summary = module.witness_summary({"requires_second_attestor": "true"}, old)
    assert summary["witness"]["status"] == "unchecked"
    assert summary["witness"]["second_attestor_met"] is False
    answer = confirm({"count_id": old["id"], "counted_minor": 20000}, user="pat")
    assert answer["status"] == 409 and answer["witness_status"] == "unchecked", answer
    stored = object_records.get_collection_record("value_account_counts", old["id"],
                                                  base_dir=till)
    assert stored["witnessed_by"] == "pat" and not stored.get("witness_status")


# --- resolve_dispute: the disputed customer's wallet, and only theirs -----------------

import test_disputes as td  # noqa: E402

ADMIN = {"user_id": "root", "roles": ["admin"]}


@pytest.mark.parametrize("identity", [None, ADMIN], ids=["manager", "admin"])
def test_resolve_dispute_with_another_customers_wallet_is_refused_and_moves_no_money(
        tmp_path, monkeypatch, identity):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    td.wallet(data_dir)                                         # ada's own
    object_records.create_collection_record(
        "wallets", {"id": "wal-bob", "owner_id": "bob@example.test", "is_active": "true"},
        base_dir=data_dir)
    payload = {"dispute_id": "dis-1", "resolution_kind": "credit", "amount_cents": "500",
               "wallet_id": "wal-bob"}
    if identity:
        payload["_identity"] = identity
    result = td.resolve(root, **payload)
    assert result["status"] == 409 and result["missing_wallet"] == "no_wallet_for_customer"
    assert td.entries(data_dir) == [] and td.refunds(data_dir) == []
    assert object_records.get_collection_record("disputes", "dis-1",
                                                base_dir=data_dir)["status"] == "open"
