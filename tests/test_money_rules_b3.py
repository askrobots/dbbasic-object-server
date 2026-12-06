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
- The independent security review of B3: the customer's account is the
  contact's staff-set linked_user_id link, never a user matched by email; an
  invoice's owner may not rewrite what the bill says; same-sale reads the
  server-set created_at; raised_by regenerates a pay link only while they
  hold the role; a count already answered keeps its old words.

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

def _at_local(day: date, hour: int = 12) -> str:
    """A stored created_at (UTC, as the server stamps it) for a local hour of ``day``."""
    from datetime import datetime, time, timezone
    moment = datetime.combine(day, time(hour)).astimezone().astimezone(timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def test_same_sale_is_unpaid_and_rung_up_today():
    today = date(2026, 12, 6)
    day = today.isoformat()
    assert object_corrections.same_sale({"created_at": _at_local(today)}, today=day, received=0)
    # Paid, another day's, or undated: not the sale in hand.
    assert not object_corrections.same_sale({"created_at": _at_local(today)}, today=day,
                                            received=1)
    assert not object_corrections.same_sale(
        {"created_at": _at_local(today - timedelta(days=1))}, today=day, received=0)
    assert not object_corrections.same_sale({}, today=day, received=0)
    assert not object_corrections.same_sale({"created_at": "not a time"}, today=day, received=0)
    assert not object_corrections.same_sale(None, today=day, received=0)


def test_same_sale_ignores_the_editable_order_date():
    """LOW 1 of the B3 review: order_date is a field the order's owner may
    edit, so it decides nothing; the server-set created_at does."""
    today = date(2026, 12, 6)
    yesterday = _at_local(today - timedelta(days=1))
    assert not object_corrections.same_sale(
        {"order_date": today.isoformat(), "created_at": yesterday},
        today=today.isoformat(), received=0)
    assert object_corrections.same_sale(
        {"order_date": "2026-12-01", "created_at": _at_local(today)},
        today=today.isoformat(), received=0)


def test_same_sale_reads_created_at_in_the_servers_local_date(monkeypatch):
    """created_at is stored in UTC; checkout's order_date is the server's
    local date. A sale rung up at 9 pm in Los Angeles is stored as the next
    day in UTC and is still today's sale there."""
    import time
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        assert object_corrections.same_sale({"created_at": "2026-12-07T05:00:00Z"},
                                            today="2026-12-06", received=0)
        assert not object_corrections.same_sale({"created_at": "2026-12-07T05:00:00Z"},
                                                today="2026-12-07", received=0)
    finally:
        monkeypatch.undo()
        time.tzset()


# --- B3b: cashier and manager at the counter ------------------------------------------

def _yesterdays(box, sale):
    """Make a sale look rung up yesterday (a tab left open), as stored."""
    yesterday = date.today() - timedelta(days=1)
    object_records.update_collection_record(
        "orders", sale["order_id"],
        {"order_date": yesterday.isoformat(), "created_at": _at_local(yesterday)},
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


def test_an_old_sale_moved_to_today_by_its_order_date_is_still_not_the_one_in_hand(cafe):
    """LOW 1 of the B3 review: an old tab whose order_date was rewritten to
    today (by whoever may edit the order) is judged by its created_at."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    _yesterdays(cafe, sale)
    object_records.update_collection_record(
        "orders", sale["order_id"], {"order_date": date.today().isoformat()},
        base_dir=cafe.data_dir, actor="test")
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 403 and body["manager_required"] is True, body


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

def _tm(make_site, *, linked="acme"):
    site = make_site("app-invoices", "app-timers", "app-projects", "app-contacts")
    users = {"boss": site.user("boss", roles=["manager"]), "dana": site.user("dana")}
    object_identity.create_user({"user_id": "acme", "email": "ap@acme.example",
                                 "status": "active"}, base_dir=site.data)
    session = object_identity.create_session({"user_id": "acme"}, base_dir=site.data)
    users["acme"] = [("authorization", f"Bearer {session['token']}")]
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    site.create("contacts", {"id": "c-acme", "first_name": "Acme", "owner_id": "boss",
                             "email": "ap@acme.example", "linked_user_id": linked})
    site.create("contacts", {"id": "c-dana", "first_name": "Dana", "owner_id": "dana",
                             "email": "ap@acme.example", "linked_user_id": "acme"})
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
                             "email": "someone@client.example", "linked_user_id": "mgr2"})
    response = _bill(site, me, customer_id="c-me")
    assert response.status == 403 and _json(response)["field"] == "customer_id", _text(response)
    assert site.rows("invoices") == []


def test_a_manager_cannot_name_an_owner_other_than_the_customer(make_site):
    site, users = _tm(make_site)
    response = _bill(site, users["boss"], customer_id="c-acme", owner_id="boss")
    assert response.status == 403 and _json(response)["field"] == "owner_id", _text(response)
    assert site.rows("invoices") == []


def test_a_customer_with_no_account_gives_an_invoice_nobody_owns(make_site):
    site, users = _tm(make_site, linked="")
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


# --- The B3 security review: who a contact is, and what an owner may rewrite -----------

def _session(site, user_id, email="", roles=(), status="active"):
    object_identity.create_user({"user_id": user_id, "email": email, "roles": list(roles),
                                 "status": status}, base_dir=site.data)
    session = object_identity.create_session({"user_id": user_id}, base_dir=site.data)
    return [("authorization", f"Bearer {session['token']}")]


def _eves_contact(make_site):
    """The reviewer's repro (HIGH): eve, a plain project member, files the
    client's contact herself and then types her own sign-in's address on it."""
    site = make_site("app-invoices", "app-timers", "app-projects", "app-contacts")
    boss = site.user("boss", roles=["manager"])
    eve = _session(site, "eve", "eve@staff.example")
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    for user in ("boss", "eve"):
        site.create("project_access", {"id": "pa-" + user, "project_id": "proj-acme",
                                       "user_id": user, "permission": "write",
                                       "owner_id": "boss"})
    response = site.call("/collections/contacts/records", method="POST", headers=eve,
                         payload={"id": "c-acme", "first_name": "Acme",
                                  "email": "ap@acme.example", "project_id": "proj-acme"})
    assert response.status == 201, _text(response)
    response = site.call("/collections/contacts/records/c-acme", method="PUT", headers=eve,
                         payload={"email": "EVE@staff.example"})
    assert response.status == 200, _text(response)
    site.create("time_logs", {"id": "t1", "project_id": "proj-acme",
                              "started_at": "2026-06-15T09:00:00Z",
                              "ended_at": "2026-06-15T10:00:00Z", "is_running": "false",
                              "billable": "true", "status": "approved",
                              "duration_seconds": "3600", "hourly_rate_cents": "15000",
                              "amount_cents": "15000", "owner_id": "boss"})
    return site, boss, eve


def test_a_contacts_email_never_makes_its_owner_the_invoices_owner(make_site):
    site, boss, eve = _eves_contact(make_site)
    response = _bill(site, boss, customer_id="c-acme", customer_email="ap@acme.example")
    assert response.status == 200, _text(response)
    (invoice,) = site.rows("invoices")
    assert (invoice["owner_id"], invoice["raised_by"]) == ("", "boss")
    assert "owner_note" in _json(response)
    path = f"/collections/invoices/records/{invoice['id']}"
    assert site.call(path, headers=eve).status in (403, 404)
    site.call(path, method="PUT", headers=eve,
              payload={"customer_email": "eve@evil.example",
                       "payment_link": "https://evil.example/pay"})
    response = site.execute("action_regenerate_portal_link", {"invoice_id": invoice["id"]}, eve)
    assert response.status == 403, _text(response)
    assert site.row("invoices", invoice["id"]) == invoice


def test_the_contacts_staff_set_link_names_the_customer_whatever_its_email(make_site):
    site, boss, eve = _eves_contact(make_site)
    _session(site, "acme", "ap@acme.example")
    response = site.call("/collections/contacts/records/c-acme", method="PUT",
                         headers=site.admin, payload={"linked_user_id": "acme"})
    assert response.status == 200, _text(response)
    assert _bill(site, boss, customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    assert invoice["owner_id"] == "acme"


def test_a_manager_links_a_contact_they_may_update(make_site):
    """The field is staff-edit; the row is still the contact rules' to grant:
    a manager links a contact they own (an admin links any)."""
    site, users = _tm(make_site, linked="")
    response = site.call("/collections/contacts/records/c-acme", method="PUT",
                         headers=users["boss"], payload={"linked_user_id": "acme"})
    assert response.status == 200, _text(response)
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    assert invoice["owner_id"] == "acme"


@pytest.mark.parametrize("status", ["disabled", "pending"])
def test_a_link_to_an_account_that_is_not_active_names_nobody(make_site, status):
    site, users = _tm(make_site, linked="gone")
    object_identity.create_user({"user_id": "gone", "email": "gone@client.example",
                                 "status": status}, base_dir=site.data)
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    assert invoice["owner_id"] == ""


@pytest.mark.parametrize("how", ["create", "update"])
def test_only_staff_may_set_a_contacts_linked_account(make_site, how):
    site, boss, eve = _eves_contact(make_site)
    if how == "create":
        response = site.call("/collections/contacts/records", method="POST", headers=eve,
                             payload={"id": "c-two", "first_name": "Two",
                                      "project_id": "proj-acme", "linked_user_id": "eve"})
        assert response.status == 403, _text(response)
        assert "linked_user_id" in _json(response).get("denied_fields", [])
        assert [row["id"] for row in site.rows("contacts")] == ["c-acme"]
    else:
        for method in ("PUT", "PATCH"):
            response = site.call("/collections/contacts/records/c-acme", method=method,
                                 headers=eve, payload={"linked_user_id": "eve"})
            assert response.status in (403, 405), (method, _text(response))
        assert not site.row("contacts", "c-acme").get("linked_user_id")
    # The contact's owner may still edit what is theirs to edit.
    response = site.call("/collections/contacts/records/c-acme", method="PUT", headers=eve,
                         payload={"notes": "call before noon"})
    assert response.status == 200, _text(response)
    # Staff may set the link (an admin here: the contact is eve's, and a
    # manager updates only a contact the contact rules let them update).
    response = site.call("/collections/contacts/records/c-acme", method="PUT",
                         headers=site.admin, payload={"linked_user_id": "eve"})
    assert response.status == 200, _text(response)
    assert site.row("contacts", "c-acme")["linked_user_id"] == "eve"


def test_the_linked_customer_does_not_own_the_contact(make_site):
    """The link is not an owner key: a contact linked to the customer is
    still the staff member's CRM row. A field named user_id would have made
    it the customer's own row by the owner fallback (read, edit, delete)."""
    site, users = _tm(make_site)
    path = "/collections/contacts/records/c-acme"
    assert site.call(path, headers=users["acme"]).status in (403, 404)
    for method, payload in (("PUT", {"notes": "mine now"}), ("DELETE", None)):
        response = site.call(path, method=method, headers=users["acme"], payload=payload)
        assert response.status in (403, 404), (method, _text(response))
    assert site.row("contacts", "c-acme")["owner_id"] == "boss"


INVOICE_STAFF_FIELDS = {"number": "PAID-IN-FULL", "notes": "settled, nothing owed",
                        "customer_id": "", "customer_email": "eve@evil.example",
                        "customer_name": "Nobody", "customer_address": "Elsewhere",
                        "payment_link": "https://evil.example/pay"}


@pytest.mark.parametrize("field", sorted(INVOICE_STAFF_FIELDS))
def test_an_invoices_owner_may_not_rewrite_what_the_bill_says(make_site, field):
    """MED: the customer owns a T&M invoice; they may not change its number,
    notes, customer or pay link. Staff may."""
    site, users = _tm(make_site)
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    path = f"/collections/invoices/records/{invoice['id']}"
    response = site.call(path, method="PUT", headers=users["acme"],
                         payload={field: INVOICE_STAFF_FIELDS[field]})
    assert response.status == 403 and field in _json(response)["denied_fields"], _text(response)
    assert site.row("invoices", invoice["id"])[field] == invoice[field]
    response = site.call(path, method="PUT", headers=users["boss"],
                         payload={field: INVOICE_STAFF_FIELDS[field]})
    assert response.status == 200, _text(response)
    assert site.row("invoices", invoice["id"])[field] == INVOICE_STAFF_FIELDS[field]


def test_whoever_may_create_an_invoice_still_fills_it_in(make_site):
    """The fields are set_on_create: a registered user's own invoice is
    created with its number and customer as before, and then only staff
    change them."""
    site, users = _tm(make_site)
    response = site.call("/collections/invoices/records", method="POST", headers=users["dana"],
                         payload={"id": "inv-dana", "number": "D-1", "customer_name": "Client",
                                  "customer_email": "c@client.example", "notes": "hi",
                                  "payment_link": "https://pay.example/d-1"})
    assert response.status == 201, _text(response)
    response = site.call("/collections/invoices/records/inv-dana", method="PUT",
                         headers=users["dana"], payload={"number": "D-2"})
    assert response.status == 403, _text(response)


def test_the_raiser_who_lost_the_role_may_not_regenerate_the_portal_link(make_site):
    """LOW 2: raised_by is a record, not a grant that outlives the role."""
    site, users = _tm(make_site)
    assert _bill(site, users["boss"], customer_id="c-acme").status == 200
    (invoice,) = site.rows("invoices")
    object_identity.set_user_roles("boss", [], base_dir=site.data)
    plain = _session_for(site, "boss")
    response = site.execute("action_regenerate_portal_link", {"invoice_id": invoice["id"]}, plain)
    assert response.status == 403 and "still hold a role" in _text(response), _text(response)
    assert site.row("invoices", invoice["id"]).get("portal_token") == invoice.get("portal_token")
    object_identity.set_user_roles("boss", ["manager"], base_dir=site.data)
    response = site.execute("action_regenerate_portal_link", {"invoice_id": invoice["id"]},
                            _session_for(site, "boss"))
    assert response.status == 200, _text(response)


def _session_for(site, user_id):
    """A new session (a role change revokes the old ones)."""
    session = object_identity.create_session({"user_id": user_id}, base_dir=site.data)
    return [("authorization", f"Bearer {session['token']}")]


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


def test_a_count_already_answered_keeps_the_answer_it_always_had(till):
    """LOW 5: only a legacy row (typed witness, no status) gets the new
    words; a count already confirmed or disputed answers as before."""
    from test_cash_count_witness import confirm
    for status in ("confirmed", "disputed"):
        row = object_records.create_collection_record(
            "value_account_counts",
            {"value_account_id": TILL, "counted_on": "2026-01-31", "counted_minor": "20000",
             "counted_by": "dan", "witnessed_by": "pat", "witness_status": status,
             "owner_id": "dan"},
            base_dir=till, actor="test", preserve_read_only=True)
        answer = confirm({"count_id": row["id"], "counted_minor": 20000}, user="pat")
        assert answer == {"status": 409, "error":
                          f"You have already answered for this count ({status})."}, answer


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
