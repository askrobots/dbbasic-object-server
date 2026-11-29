"""Do apply_count, render_pdf and generate_tm_invoice check who is asking?

A reviewer suspected, without verifying, that these three actions had no
owner or permission check (2026-11-28). Each is driven here end to end
through the real ASGI app with permission enforcement ON and real sessions
(the Site fixture from test_findings_access_control), as a signed-in user
who does NOT own the records the request names.

Outcome, verified before the fixes:

- action_apply_count: CONFIRMED. Any signed-in user could post a count
  against anybody's product at anybody's location; it wrote a stock move
  that changed the owner's derived stock, and the answer told the caller
  the owner's on-hand quantity.
- action_render_pdf: CONFIRMED for {kind, source}. Any signed-in user could
  name another user's invoice and receive its full rendered HTML (customer,
  lines, amounts) in the 409 body. The {token} path is unchanged: the token
  is the bearer capability the public /d/{token} page already honours.
- action_generate_tm_invoice: REFUTED. The object itself checks nothing,
  but its only execute grant is `role:manager`, and the server refuses
  everybody else before the object runs; a manager may already read and
  update every time log and expense, which is all the action does to them.
  Pinned here so that loosening the grant fails a test.
"""

from __future__ import annotations

import json

import object_records
import test_findings_access_control as fac

make_site = fac.make_site   # the fixture


def _json(response):
    return json.loads(response.body.decode("utf-8"))


# --- apply_count --------------------------------------------------------------

def _catalog(make_site):
    site = make_site("app-catalog")
    dan = site.user("dan")
    eve = site.user("eve")
    site.create("products", {"id": "p-dan", "name": "Mug", "sku": "MUG",
                             "product_type": "physical", "cost_cents": "250",
                             "price_cents": "1000", "currency": "USD",
                             "is_active": "true", "owner_id": "dan"})
    site.create("locations", {"id": "loc-dan", "name": "Dan's shelf",
                              "location_type": "warehouse", "owner_id": "dan"})
    site.create("locations", {"id": "loc-supplier", "name": "Supplier",
                              "location_type": "supplier", "owner_id": "dan"})
    site.create("stock_moves", {"id": "m-in", "product_id": "p-dan",
                                "from_location_id": "loc-supplier",
                                "to_location_id": "loc-dan", "quantity": "10",
                                "unit_cost_cents": "250", "reason": "purchase",
                                "occurred_at": "2026-06-01", "owner_id": "dan"})
    return site, dan, eve


def test_apply_count_refuses_someone_elses_product(make_site):
    site, dan, eve = _catalog(make_site)
    response = site.execute("action_apply_count",
                            {"product_id": "p-dan", "location_id": "loc-dan",
                             "counted_qty": "0"}, eve)
    body = _json(response)
    moves = site.rows("stock_moves")
    assert [m["id"] for m in moves] == ["m-in"], (
        f"eve's count wrote {len(moves) - 1} move(s) into dan's stock: {body}")
    assert "on_hand_before" not in json.dumps(body), body
    assert body.get("status") == 404 or response.status == 404, body


def test_apply_count_refuses_someone_elses_location(make_site):
    site, dan, eve = _catalog(make_site)
    site.create("products", {"id": "p-eve", "name": "Cup", "sku": "CUP",
                             "product_type": "physical", "cost_cents": "100",
                             "price_cents": "500", "currency": "USD",
                             "is_active": "true", "owner_id": "eve"})
    response = site.execute("action_apply_count",
                            {"product_id": "p-eve", "location_id": "loc-dan",
                             "counted_qty": "5"}, eve)
    body = _json(response)
    assert [m["id"] for m in site.rows("stock_moves")] == ["m-in"], body
    assert body.get("status") == 404, body


def test_apply_count_still_works_for_the_owner(make_site):
    site, dan, eve = _catalog(make_site)
    response = site.execute("action_apply_count",
                            {"product_id": "p-dan", "location_id": "loc-dan",
                             "counted_qty": "9", "counted_on": "2026-06-02"}, dan)
    body = _json(response)
    assert body.get("status") == 200 and body["variance"] == "-1", body
    assert len(site.rows("stock_moves")) == 2


# --- render_pdf ---------------------------------------------------------------

def _invoices(make_site):
    site = make_site("app-settings", "app-documents", "app-invoices")
    dan = site.user("dan")
    eve = site.user("eve")
    site.create("app_settings", {"id": "s-biz", "key": "business.name",
                                 "value": "Dan's Shop"})
    site.create("invoices", {"id": "inv-dan", "number": "INV-7001",
                             "customer_name": "Secret Customer Ltd",
                             "status": "sent", "issue_date": "2026-06-01",
                             "due_date": "2026-06-15", "currency": "USD",
                             "subtotal_cents": "123400", "total_cents": "123400",
                             "owner_id": "dan"})
    site.create("invoice_lines", {"id": "il-1", "invoice_id": "inv-dan",
                                  "description": "Confidential retainer",
                                  "quantity": "1", "unit_price_cents": "123400",
                                  "line_total_cents": "123400", "owner_id": "dan"})
    return site, dan, eve


def test_render_pdf_does_not_render_someone_elses_invoice(make_site):
    site, dan, eve = _invoices(make_site)
    response = site.execute("action_render_pdf",
                            {"kind": "invoice", "source": "invoices/inv-dan"}, eve)
    text = response.body.decode("utf-8", "replace")
    assert "Secret Customer" not in text and "Confidential retainer" not in text, (
        f"eve received dan's invoice: {text[:300]}")
    assert _json(response).get("status") == 404


def test_render_pdf_still_renders_the_owners_invoice(make_site):
    site, dan, eve = _invoices(make_site)
    body = _json(site.execute("action_render_pdf",
                              {"kind": "invoice", "source": "invoices/inv-dan"}, dan))
    assert body.get("status") == 409            # no engine: the honest refusal
    assert "Secret Customer" in body["html"] and "Confidential retainer" in body["html"]


# --- generate_tm_invoice ------------------------------------------------------

def _tm(make_site):
    site = make_site("app-invoices", "app-timers", "app-projects")
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    site.create("time_logs", {"id": "t1", "project_id": "proj-acme",
                              "started_at": "2026-06-15T09:00:00Z",
                              "ended_at": "2026-06-15T10:00:00Z",
                              "is_running": "false", "billable": "true",
                              "status": "approved", "duration_seconds": "3600",
                              "hourly_rate_cents": "15000", "amount_cents": "15000",
                              "owner_id": "dana"})
    return site


def test_generate_tm_invoice_is_refused_to_a_user_who_is_not_a_manager(make_site):
    site = _tm(make_site)
    eve = site.user("eve")
    dana = site.user("dana")               # owns the hours, still not a biller
    for who in (eve, dana):
        response = site.execute("action_generate_tm_invoice",
                                {"project_id": "proj-acme",
                                 "through_date": "2026-06-30"}, who)
        assert response.status == 403, response.body[:200]
    assert site.rows("invoices") == []
    assert site.row("time_logs", "t1")["status"] == "approved"


def test_generate_tm_invoice_runs_for_a_manager(make_site):
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    response = site.execute("action_generate_tm_invoice",
                            {"project_id": "proj-acme",
                             "through_date": "2026-06-30"}, boss)
    assert response.status == 200, response.body[:300]
    assert _json(response).get("invoiced") == 1
    assert len(site.rows("invoices")) == 1
