"""A require rule holds where code reads storage without asking the engine.

Found in review: an owner-scoped fold (GET /api/stock, GET /api/finance/
summary, the pages they mirror) filtered rows on owner_id == the caller and
nothing else, and package objects exempted from the access guard as "the
caller's own rows" or "role-only" read and wrote rows the same way. Both
claims were "strictly tighter than the engine" until require: a require can
fence a person out of some of their OWN rows, or a manager out of some rows
their role reads. Each now passes what it reads through the caller's
require rules (object_access.Access.fenced / within_requires) and every
write it makes for a person through ``row_check=access.row_check(...)``,
which storage asks of the final row under its lock.
tests/test_object_access_guard.py holds every such object to that
mechanically.

Everything here goes through the real HTTP app (object_server.app over
ASGI) with permissions enforced.
"""

from __future__ import annotations

import json

import pytest

import object_permission_store
import test_findings_access_control as fac

make_site = fac.make_site   # the fixture


def _json(response):
    return json.loads(response.body.decode("utf-8"))


def _add_rules(site, *rules):
    policy = object_permission_store.read_stored_payload(site.data)
    policy["rules"].extend(rules)
    response = site.call("/permissions/policy", method="PUT", payload={"policy": policy},
                         headers=site.admin)
    assert response.status == 200, response.body[:300]


def _require(principal, actions, collection, row_filter):
    return {"effect": "require", "principal": principal, "actions": actions,
            "collection": collection, "row_filter": row_filter, "reason": "fenced in review"}


# --- server folds -------------------------------------------------------------------

def _stock(make_site, *more):
    site = make_site("app-catalog", *more)
    zed = site.user("zed")
    for pid in ("p-ok", "p-fenced"):
        site.create("products", {"id": pid, "name": pid, "owner_id": "zed"})
    site.create("locations", {"id": "loc1", "name": "shelf", "owner_id": "zed"})
    for mid, pid in (("m1", "p-ok"), ("m2", "p-fenced")):
        site.create("stock_moves", {"id": mid, "product_id": pid, "to_location_id": "loc1",
                                    "quantity": "5", "reason": "purchase", "owner_id": "zed"})
    return site, zed


def test_api_stock_folds_only_the_moves_the_callers_require_rules_let_through(make_site):
    site, zed = _stock(make_site)
    before = _json(site.call("/api/stock", headers=zed))
    assert sorted(t["product_id"] for t in before["totals"]) == ["p-fenced", "p-ok"]
    _add_rules(site, _require("registered", ["read"], "stock_moves", {"product_id": "p-ok"}))
    listed = _json(site.call("/collections/stock_moves/records", headers=zed))
    assert [r["id"] for r in listed["records"]] == ["m1"]
    after = _json(site.call("/api/stock", headers=zed))
    assert [t["product_id"] for t in after["totals"]] == ["p-ok"], "the fold agrees with the list"
    assert [lv["product_id"] for lv in after["levels"]] == ["p-ok"]
    every = _json(site.call("/api/stock", headers=site.user("root", roles=["admin"])))
    assert every["totals"] == [], "an admin owns no moves: owner scoping is unchanged"


def test_the_stock_page_shows_only_the_fenced_levels(make_site):
    site, zed = _stock(make_site)
    _add_rules(site, _require("registered", ["read"], "stock_moves", {"product_id": "p-ok"}))
    page = site.call("/objects/site_stock", headers=zed, html=True).body.decode("utf-8")
    assert "p-ok" in page and "p-fenced" not in page


def test_api_finance_summary_folds_only_journals_the_require_lets_through(make_site):
    site = make_site("app-finance")
    zed = site.user("zed")
    for entity in ("e1", "e2"):
        site.create("entities", {"id": entity, "name": entity, "owner_id": "zed"})
    site.create("fin_accounts", {"id": "a-cash", "name": "Cash", "code": "1000",
                                 "account_type": "asset", "owner_id": "zed"})
    for jid, entity, cents in (("j-ok", "e1", "100"), ("j-fenced", "e2", "500")):
        site.create("fin_journals", {"id": jid, "status": "posted", "date": "2026-11-01",
                                     "entity_id": entity, "owner_id": "zed"})
        site.create("fin_journal_lines", {"id": f"{jid}-l", "journal_id": jid, "account_id": "a-cash",
                                          "debit_cents": cents, "credit_cents": "0", "owner_id": "zed"})
    before = _json(site.call("/api/finance/summary", headers=zed))["rows"]
    assert [r["debit_total_cents"] for r in before] == [600]
    _add_rules(site, _require("registered", ["read"], "fin_journals", {"entity_id": "e1"}))
    after = _json(site.call("/api/finance/summary", headers=zed))["rows"]
    assert [r["debit_total_cents"] for r in after] == [100]
    page = site.call("/objects/site_trial_balance", headers=zed, html=True).body.decode("utf-8")
    assert "1.00" in page and "6.00" not in page and "5.00" not in page


def test_a_share_of_an_own_row_outside_a_require_is_refused_like_a_missing_one(make_site):
    site, zed = _stock(make_site, "app-share")
    site.user("amy")
    _add_rules(site, _require("registered", ["read"], "stock_moves", {"product_id": "p-ok"}))
    fenced = site.call("/api/share", method="POST", headers=zed,
                       payload={"collection": "stock_moves", "record_id": "m2", "user_id": "amy"})
    assert fenced.status == 404, fenced.body[:200]
    inside = site.call("/api/share", method="POST", headers=zed,
                       payload={"collection": "stock_moves", "record_id": "m1", "user_id": "amy"})
    assert inside.status in (200, 201), inside.body[:200]


# --- exempt package objects -------------------------------------------------------------

def _tm(make_site):
    site = make_site("app-invoices", "app-timers", "app-projects")
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    for log_id, notes in (("t-ok", "ok"), ("t-fenced", "fenced")):
        site.create("time_logs", {"id": log_id, "project_id": "proj-acme", "notes": notes,
                                  "started_at": "2026-06-15T09:00:00Z", "ended_at": "2026-06-15T10:00:00Z",
                                  "is_running": "false", "billable": "true", "status": "approved",
                                  "duration_seconds": "3600", "hourly_rate_cents": "15000",
                                  "amount_cents": "15000", "owner_id": "dana"})
    return site


def test_preferences_answer_only_through_the_callers_fence(make_site):
    site = make_site("app-settings")
    zed = site.user("zed")
    for pref_id, key in (("u-ok", "theme"), ("u-fenced", "secret")):
        site.create("user_prefs", {"id": pref_id, "owner_id": "zed", "key": key, "value": "v"})
    _add_rules(site, _require("registered", ["read", "create", "update"], "user_prefs",
                              {"key": "theme"}))
    assert _json(site.call("/prefs", headers=zed))["prefs"] == {"theme": "v"}
    assert site.call("/prefs/secret", headers=zed).status == 404
    # a fenced row is refused, not shadowed by a second row for the same key
    changed = site.call("/prefs/secret", method="PUT", headers=zed, payload={"value": "w"})
    assert changed.status == 403, changed.body[:200]
    created = site.call("/prefs/other", method="PUT", headers=zed, payload={"value": "w"})
    assert created.status == 403, created.body[:200]
    assert sorted((r["key"], r["value"]) for r in site.rows("user_prefs")) == [
        ("secret", "v"), ("theme", "v")]
    assert site.call("/prefs/theme", method="PUT", headers=zed, payload={"value": "w"}).status == 200


def test_a_fenced_preference_is_refused_not_shadowed_by_a_new_row(make_site):
    """A fence on reading and changing preferences but not on creating them:
    the fenced row must still refuse the write, not be hidden and replaced
    by a second row for the same key."""
    site = make_site("app-settings")
    zed = site.user("zed")
    site.create("user_prefs", {"id": "u-fenced", "owner_id": "zed", "key": "secret", "value": "v"})
    _add_rules(site, _require("registered", ["read", "update"], "user_prefs", {"key": "theme"}))
    changed = site.call("/prefs/secret", method="PUT", headers=zed, payload={"value": "w"})
    assert changed.status == 403, changed.body[:200]
    assert [(r["key"], r["value"]) for r in site.rows("user_prefs")] == [("secret", "v")]


@pytest.mark.parametrize("actions", [["read", "update"], ["update"]])
def test_a_managers_role_only_invoice_run_bills_only_rows_inside_their_require(make_site, actions):
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    _add_rules(site, _require("role:manager", actions, "time_logs", {"notes": "ok"}))
    response = site.execute("action_generate_tm_invoice",
                            {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss)
    assert response.status == 200, response.body[:300]
    body = _json(response)
    assert (body["invoiced"], body["entries_billed"], body["time_cents"]) == (1, 1, 15000)
    # left out before claiming, not refused mid-claim (which stops the run)
    assert "warning" not in body, body
    assert site.row("time_logs", "t-ok")["status"] == "billed"
    fenced = site.row("time_logs", "t-fenced")
    assert (fenced["status"], fenced.get("invoice_id") or "") == ("approved", "")


def test_without_the_require_the_same_run_bills_both(make_site):
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    body = _json(site.execute("action_generate_tm_invoice",
                              {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss))
    assert body["entries_billed"] == 2


def test_a_require_on_the_invoice_itself_stops_the_run_before_anything_is_claimed(make_site):
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    _add_rules(site, _require("role:manager", ["create", "update"], "invoices",
                              {"customer_name": "Somebody else"}))
    response = site.execute("action_generate_tm_invoice",
                            {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss)
    assert response.status == 403, response.body[:300]
    assert site.rows("invoices") == []
    assert {r["status"] for r in site.rows("time_logs")} == {"approved"}


def test_a_read_only_require_on_time_logs_keeps_the_fenced_entry_off_the_invoice(make_site):
    """Fenced for read alone: the update fence would let the claim through,
    so only the read fence keeps the entry off the run."""
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    _add_rules(site, _require("role:manager", ["read"], "time_logs", {"notes": "ok"}))
    body = _json(site.execute("action_generate_tm_invoice",
                              {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss))
    assert (body["entries_billed"], body["time_cents"]) == (1, 15000), body
    assert site.row("time_logs", "t-fenced")["status"] == "approved"


@pytest.mark.parametrize("rule", [
    # holds on the header as created (total 0), not on the finished invoice
    _require("role:manager", ["update"], "invoices", {"total_cents": "0"}),
    _require("role:manager", ["create"], "invoice_lines", {"description": "nothing billable"}),
], ids=["finished-total", "lines"])
def test_a_require_the_finished_invoice_or_its_lines_fail_stops_the_run_before_any_claim(make_site, rule):
    site = _tm(make_site)
    boss = site.user("boss", roles=["manager"])
    _add_rules(site, rule)
    response = site.execute("action_generate_tm_invoice",
                            {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss)
    assert response.status == 403, response.body[:300]
    assert site.rows("invoices") == [] and site.rows("invoice_lines") == []
    assert {r["status"] for r in site.rows("time_logs")} == {"approved"}


def test_an_own_rows_timer_outside_a_require_cannot_be_seen_or_stopped(make_site):
    site = make_site("app-timers")
    zed = site.user("zed")
    site.create("time_logs", {"id": "run-1", "notes": "fenced", "started_at": "2026-12-06T09:00:00Z",
                              "is_running": "true", "owner_id": "zed"})
    _add_rules(site, _require("registered", ["read", "update"], "time_logs", {"notes": "ok"}))
    stop = site.execute("site_timer_actions", {"action": "stop"}, zed)
    assert stop.status == 409, stop.body[:200]
    by_id = site.execute("site_timer_actions", {"action": "stop", "time_log_id": "run-1"}, zed)
    assert by_id.status == 404, by_id.body[:200]
    assert site.row("time_logs", "run-1")["is_running"] == "true"


def test_a_timer_start_outside_the_fence_is_refused_by_the_storage_row_check(make_site):
    site = make_site("app-timers")
    zed = site.user("zed")
    _add_rules(site, _require("registered", ["create"], "time_logs", {"notes": "ok"}))
    started = site.execute("site_timer_actions", {"action": "start", "notes": "not ok"}, zed)
    assert started.status == 403, started.body[:200]
    assert _json(started)["code"] == "forbidden"
    assert site.rows("time_logs") == []


# --- an object that asked can() of the row before its change ---------------------------

def test_confirming_a_scan_is_refused_when_the_confirmed_row_would_leave_the_fence(make_site):
    site = make_site("app-intake", "app-finance")
    alice = site.user("alice")
    site.create("scans", {
        "id": "scan-a", "filename": "a.jpg", "status": "extracted",
        "extracted": json.dumps({"vendor": "V", "total_cents": 4200, "date": "2026-11-01"}),
        "ocr_engine": "test", "owner_id": "alice"})
    _add_rules(site, _require("registered", ["update"], "scans",
                              {"status": {"op": "ne", "value": "confirmed"}}))
    done = site.execute("action_confirm_scan", {"scan_id": "scan-a", "amount_cents": "4200"}, alice)
    assert done.status == 403, done.body[:300]
    assert site.rows("expenses") == [], "refused before the expense was written"
    assert site.row("scans", "scan-a")["status"] == "extracted"


# --- the choke point itself ------------------------------------------------------------

def _access(tmp_path, identity, rules):
    import object_access
    (tmp_path / "permissions").mkdir(exist_ok=True)
    object_permission_store.policy_path(tmp_path).write_text(json.dumps({"rules": rules}))
    return object_access.Access(identity, base_dir=tmp_path)


ROWS = [{"id": "1", "k": "ok"}, {"id": "2", "k": "no"}, {"id": "3"}]


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")


def test_fenced_within_requires_and_row_check_answer_the_engines_require_step(tmp_path, enforced):
    fence = _require("registered", ["read", "update"], "c", {"k": "ok"})
    zed = _access(tmp_path, {"user_id": "zed"}, [fence])
    assert [r["id"] for r in zed.fenced("c", ROWS)] == ["1"]
    assert zed.fenced("other", ROWS) == ROWS
    assert zed.within_requires("update", "c", ROWS[0]) and not zed.within_requires("update", "c", ROWS[2])
    check = zed.row_check("update", "c")
    assert check(ROWS[0]) is None and "Nothing was written" in check(ROWS[1])
    root = _access(tmp_path, {"user_id": "root", "roles": ["admin"]}, [fence])
    assert root.fenced("c", ROWS) == ROWS and root.row_check("update", "c") is None


def test_without_a_require_rule_nothing_is_asked(tmp_path, enforced):
    zed = _access(tmp_path, {"user_id": "zed"}, [])
    assert zed.fenced("c", ROWS) == ROWS
    assert zed.row_check("create", "c") is None


def test_an_unreadable_policy_is_not_read_as_no_rows(tmp_path, enforced):
    """fenced, within_requires and row_check raise rather than answering
    "nothing": a fold over no rows reads as "nothing to bill" or "no timer
    running", a wrong answer rather than a refusal."""
    import object_access
    (tmp_path / "permissions").mkdir(exist_ok=True)
    object_permission_store.policy_path(tmp_path).write_text("{not json")
    zed = object_access.Access({"user_id": "zed"}, base_dir=tmp_path)
    with pytest.raises(object_access.PolicyUnreadableError):
        zed.fenced("c", ROWS)
    with pytest.raises(object_access.PolicyUnreadableError):
        zed.within_requires("read", "c", ROWS[0])
    with pytest.raises(object_access.PolicyUnreadableError):
        zed.row_check("create", "c")
    with pytest.raises(object_access.PolicyUnreadableError):
        zed.refuse_if_fenced("c", ROWS)


def test_with_enforcement_off_every_fence_is_a_no_op_whatever_the_policy(tmp_path, monkeypatch):
    """Off, the record API applies no rule; the fences an object applies
    itself do not either, and never consult the policy: a box without
    enforcement answers as it did before require rules existed."""
    import object_access
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", raising=False)
    zed = _access(tmp_path, {"user_id": "zed"}, [_require("registered", ["read"], "c", {"k": "ok"})])
    assert zed.fenced("c", ROWS) == ROWS and zed.within_requires("read", "c", ROWS[2])
    assert zed.row_check("create", "c") is None and zed.fenced_row("c", ROWS[1]) == ROWS[1]
    zed.refuse_if_fenced("c", ROWS)
    object_permission_store.policy_path(tmp_path).write_text("{not json")
    broken = object_access.Access({"user_id": "zed"}, base_dir=tmp_path)
    assert broken.fenced("c", ROWS) == ROWS and broken.row_check("update", "c") is None


def test_refuse_if_fenced_refuses_a_gate_whose_evidence_is_fenced(tmp_path, enforced):
    import object_access
    zed = _access(tmp_path, {"user_id": "zed"}, [_require("registered", ["read"], "c", {"k": "ok"})])
    zed.refuse_if_fenced("c", ROWS[:1])
    zed.refuse_if_fenced("c", [])
    with pytest.raises(object_access.EvidenceFencedError):
        zed.refuse_if_fenced("c", ROWS)
    root = _access(tmp_path, {"user_id": "root", "roles": ["admin"]}, [])
    root.refuse_if_fenced("c", ROWS)


# --- second review: shadowed rows, unreadable policy, enforcement off, reversals -----

def _break_policy(site):
    (site.data / "permissions" / "policy.json").write_text('{"rules": "nope"}')


def test_a_timer_start_is_refused_when_a_running_timer_is_fenced_out(make_site):
    site = make_site("app-timers")
    zed = site.user("zed")
    site.create("time_logs", {"id": "run-1", "notes": "fenced", "started_at": "2026-12-06T09:00:00Z",
                              "is_running": "true", "owner_id": "zed"})
    _add_rules(site, _require("registered", ["read", "update"], "time_logs", {"notes": "ok"}))
    started = site.execute("site_timer_actions", {"action": "start", "notes": "ok"}, zed)
    assert started.status == 403, started.body[:200]
    assert [r["id"] for r in site.rows("time_logs") if r.get("is_running") == "true"] == ["run-1"]


def test_with_enforcement_on_an_unreadable_policy_stops_objects_with_503(make_site):
    site = _tm(make_site)
    zed = site.user("zed")
    boss = site.user("boss", roles=["manager"])
    site.create("time_logs", {"id": "run-1", "notes": "x", "started_at": "2026-12-06T09:00:00Z",
                              "is_running": "true", "owner_id": "zed"})
    _break_policy(site)
    stop = site.execute("site_timer_actions", {"action": "stop"}, zed)
    assert stop.status == 503, stop.body[:200]
    assert site.row("time_logs", "run-1")["is_running"] == "true"
    billed = site.execute("action_generate_tm_invoice",
                          {"project_id": "proj-acme", "through_date": "2026-06-30"}, boss)
    assert billed.status == 503, billed.body[:200]
    assert site.rows("invoices") == []


def test_with_enforcement_off_an_unreadable_policy_changes_no_object(make_site, monkeypatch):
    """The reviewer's probe: before require rules (eaf4256) a box with
    enforcement off and a broken policy file still took a basket and started
    a timer. It must still."""
    site = make_site("app-shop", "app-timers")
    zed = site.user("zed")
    site.create("products", {"id": "p1", "name": "Tote", "price_cents": "500", "status": "active",
                             "owner_id": "shop"})
    _break_policy(site)
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    cart = site.execute("action_cart", {"action": "add", "product_id": "p1", "quantity": 1}, zed)
    assert cart.status == 200 and _json(cart).get("cart_id"), cart.body[:200]
    started = site.execute("site_timer_actions", {"action": "start", "notes": "x"}, zed)
    assert started.status == 200 and _json(started)["status"] == "ok", started.body[:200]


def test_with_enforcement_off_the_server_folds_are_unfenced_as_before(make_site, monkeypatch):
    site, zed = _stock(make_site, "app-settings")
    site.create("user_prefs", {"id": "u-1", "owner_id": "zed", "key": "secret", "value": "v"})
    _add_rules(site, _require("registered", ["read"], "stock_moves", {"product_id": "p-ok"}),
               _require("registered", ["read", "update"], "user_prefs", {"key": "theme"}))
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    levels = _json(site.call("/api/stock", headers=zed))["levels"]
    assert sorted(level["product_id"] for level in levels) == ["p-fenced", "p-ok"]
    assert _json(site.call("/prefs", headers=zed))["prefs"] == {"secret": "v"}
    assert site.call("/prefs/secret", method="PUT", headers=zed, payload={"value": "w"}).status == 200
    _break_policy(site)
    assert _json(site.call("/prefs", headers=zed))["prefs"] == {"secret": "w"}
    assert site.call("/api/flags", headers=zed).status == 200


def test_with_enforcement_on_an_unreadable_policy_is_503_not_empty(make_site):
    site, zed = _stock(make_site, "app-settings")
    site.create("user_prefs", {"id": "u-1", "owner_id": "zed", "key": "theme", "value": "v"})
    _break_policy(site)
    for path in ("/prefs", "/api/stock", "/api/finance/summary", "/api/flags"):
        answer = site.call(path, headers=zed)
        assert answer.status == 503, (path, answer.status, answer.body[:200])


def _books(make_site):
    site = make_site("app-finance")
    kim = site.user("kim", roles=["finance"])
    site.create("entities", {"id": "e1", "name": "e1", "owner_id": "kim"})
    for account in ("a-cash", "a-sales"):
        site.create("fin_accounts", {"id": account, "name": account, "code": account,
                                     "account_type": "asset", "owner_id": "kim"})
    site.create("fin_journals", {"id": "j1", "status": "posted", "date": "2026-11-01",
                                 "entity_id": "e1", "owner_id": "kim"})
    for line, account, dr, cr, memo in (("l1", "a-cash", "100", "0", "ok"),
                                        ("l2", "a-sales", "0", "100", "fenced")):
        site.create("fin_journal_lines", {"id": line, "journal_id": "j1", "account_id": account,
                                          "debit_cents": dr, "credit_cents": cr, "memo": memo,
                                          "owner_id": "kim"})
    return site, kim


@pytest.mark.parametrize("rule", [
    _require("role:finance", ["create"], "fin_journals", {"kind": "standard"}),
    _require("role:finance", ["create"], "fin_journal_lines", {"memo": "never"}),
    _require("role:finance", ["read"], "fin_journal_lines", {"memo": "ok"}),
], ids=["reversing-header", "mirror-lines", "a-fenced-source-line"])
def test_a_reversal_is_refused_before_anything_is_booked_when_a_require_fences_it(make_site, rule):
    site, kim = _books(make_site)
    _add_rules(site, rule)
    reversed_ = site.execute("action_reverse_journal", {"journal_id": "j1"}, kim)
    assert reversed_.status == 403, reversed_.body[:300]
    assert [j["id"] for j in site.rows("fin_journals")] == ["j1"]
    assert sorted(line["id"] for line in site.rows("fin_journal_lines")) == ["l1", "l2"]


def test_without_the_require_the_reversal_books(make_site):
    site, kim = _books(make_site)
    reversed_ = site.execute("action_reverse_journal", {"journal_id": "j1"}, kim)
    assert reversed_.status == 200, reversed_.body[:300]
    assert len(site.rows("fin_journals")) == 2
