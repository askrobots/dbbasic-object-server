"""Package objects decide an owner's powers through the permission engine.

Security review of DRON A5, MED-2: package objects were a second ownership
path. An object compared a row's owner_id with the caller and acted on
that alone (reverse a journal, regenerate an invoice's portal link, stop a
timer, show an unpublished page, ...), so "an owner gets only what a rule
grants" (`"combining": "dron-1"`) held at the engine and not in the
objects. Each such grant now asks the engine as well
(object_access.Access.can / visible): owning the row narrows the engine's
answer, never replaces it. Under legacy the engine's owner fallback grants
the owner what it always did; under dron-1 only a rule does.

Each test runs a real install (tests/test_findings_access_control.py's
make_site) twice, with the package's rules that grant owners taken out so
only the fallback is left to grant: legacy lets the owner act, dron-1
refuses. A third run keeps the rules: dron-1 then lets the owner act too.
tests/test_object_access_guard.py holds new direct owner comparisons in
packages/ to this (test_no_package_object_grants_by_owner_id_alone).
"""

from __future__ import annotations

import json

import pytest

import object_permission_store
import test_findings_access_control as fac

make_site = fac.make_site   # the fixture

LEGACY, DRON_1 = None, "dron-1"


def _set_policy(site, *, combining, drop=(), add=()):
    """The installed policy with each rule ``drop`` picks taken out (and
    ``add`` appended), under ``combining``, written as an operator's editor
    would (a stored dron-1 file loads; a save through the API asks for the
    confirmed report)."""
    payload = object_permission_store.read_stored_payload(site.data)
    payload["rules"] = [rule for rule in payload["rules"] if not any(pick(rule) for pick in drop)]
    payload["rules"].extend(add)
    if combining:
        payload["combining"] = combining
    else:
        payload.pop("combining", None)
    path = object_permission_store.policy_path(site.data)
    path.write_text(json.dumps(payload))
    object_permission_store._POLICY_CACHE.clear()


def _owner_grants(collection):
    """The rules that give a collection's owners anything: an allow
    filtered on an owner key, and the owner_fallback opt-out deny."""
    def pick(rule):
        if rule.get("collection") != collection:
            return False
        if rule.get("principal") == "owner_fallback":
            return True
        keys = set((rule.get("row_filter") or {}).keys())
        return rule.get("effect") == "allow" and bool(keys & {"owner_id", "user_id", "created_by"})
    return pick


MODES = [(LEGACY, True), (DRON_1, False)]


# --- app-finance: reverse_journal ------------------------------------------------

def _journal(make_site):
    site = make_site("app-finance")
    ola = site.user("ola")   # owns the journal, holds no books role
    site.create("entities", {"id": "e1", "name": "e1", "owner_id": "ola"})
    for account in ("a-cash", "a-sales"):
        site.create("fin_accounts", {"id": account, "name": account, "code": account,
                                     "account_type": "asset", "owner_id": "ola"})
    site.create("fin_journals", {"id": "j1", "status": "posted", "date": "2026-11-01",
                                 "entity_id": "e1", "owner_id": "ola"})
    for line, account, dr, cr in (("l1", "a-cash", "100", "0"), ("l2", "a-sales", "0", "100")):
        site.create("fin_journal_lines", {"id": line, "journal_id": "j1", "account_id": account,
                                          "debit_cents": dr, "credit_cents": cr, "owner_id": "ola"})
    return site, ola


# app-finance grants execute on action_reverse_journal to its keepers only
# (role finance, role owner), who reverse any journal anyway; the owner's
# own path matters where an operator lets more people run it.
RUN_REVERSE = {"effect": "allow", "principal": "registered", "actions": ["execute"],
               "object_id": "action_reverse_journal", "reason": "an operator lets everyone run it"}


@pytest.mark.parametrize("combining,allowed", MODES)
def test_a_journals_owner_reverses_it_only_where_the_engine_lets_them(make_site, combining, allowed):
    site, ola = _journal(make_site)
    _set_policy(site, combining=combining,
                drop=[_owner_grants("fin_journals"), _owner_grants("fin_journal_lines")],
                add=[RUN_REVERSE])
    answer = site.execute("action_reverse_journal", {"journal_id": "j1"}, ola)
    assert (answer.status == 200) is allowed, answer.body[:300]
    assert len(site.rows("fin_journals")) == (2 if allowed else 1)


def test_with_the_shipped_opt_out_a_journals_owner_without_a_books_role_is_refused(make_site):
    """app-finance switches the owner fallback off for fin_journals (read,
    update, delete), so owning a journal gives its owner nothing there. The
    object used to let them reverse it anyway; it no longer does, under
    either mode. On a stock install nobody notices: only the keepers may
    run the action. The bookkeeper (role finance), role owner and an admin
    still reverse any journal (tests/test_permission_require_owner_folds.py)."""
    site, ola = _journal(make_site)
    _set_policy(site, combining=LEGACY, add=[RUN_REVERSE])
    answer = site.execute("action_reverse_journal", {"journal_id": "j1"}, ola)
    assert answer.status == 403, answer.body[:300]


# --- app-invoices: regenerate_portal_link ---------------------------------------------

@pytest.mark.parametrize("combining,allowed", MODES + [(DRON_1, "with the rules")])
def test_an_invoices_owner_regenerates_its_link_only_where_the_engine_lets_them(make_site, combining, allowed):
    site = make_site("app-invoices")
    ola = site.user("ola")
    site.create("invoices", {"id": "inv1", "number": "INV-1", "status": "sent", "customer_name": "Ola",
                             "portal_token": "old-token", "owner_id": "ola"})
    keep_rules = allowed == "with the rules"
    _set_policy(site, combining=combining, drop=() if keep_rules else [_owner_grants("invoices")])
    answer = site.execute("action_regenerate_portal_link", {"invoice_id": "inv1"}, ola)
    assert (answer.status == 200) is bool(allowed), answer.body[:300]
    assert (site.row("invoices", "inv1")["portal_token"] == "old-token") is not bool(allowed)


# --- app-timers: timer_actions ----------------------------------------------------------

@pytest.mark.parametrize("combining,allowed", MODES + [(DRON_1, "with the rules")])
def test_a_timers_owner_stops_and_sees_it_only_where_the_engine_lets_them(make_site, combining, allowed):
    site = make_site("app-timers")
    zed = site.user("zed")
    site.create("time_logs", {"id": "run-1", "notes": "", "started_at": "2026-12-06T09:00:00Z",
                              "is_running": "true", "owner_id": "zed"})
    keep_rules = allowed == "with the rules"
    _set_policy(site, combining=combining, drop=() if keep_rules else [_owner_grants("time_logs")])
    running = site.call("/objects/site_timer_actions", query="action=running", headers=zed)
    assert running.status == 200, running.body[:300]
    shown = json.loads(running.body)["time_log"]
    assert (shown is not None and shown["id"] == "run-1") is bool(allowed), shown
    by_id = site.execute("site_timer_actions", {"action": "stop", "time_log_id": "run-1"}, zed)
    assert (by_id.status == 200) is bool(allowed), by_id.body[:300]
    assert (site.row("time_logs", "run-1")["is_running"] == "false") is bool(allowed)


def test_a_running_timer_its_owner_may_not_stop_refuses_a_new_start(make_site):
    """One running timer per person: under dron-1 with no rule, the start
    must not leave the old one running beside the new."""
    site = make_site("app-timers")
    zed = site.user("zed")
    site.create("time_logs", {"id": "run-1", "notes": "", "started_at": "2026-12-06T09:00:00Z",
                              "is_running": "true", "owner_id": "zed"})
    _set_policy(site, combining=DRON_1, drop=[_owner_grants("time_logs")])
    started = site.execute("site_timer_actions", {"action": "start"}, zed)
    assert started.status == 403, started.body[:300]
    assert [row["id"] for row in site.rows("time_logs")] == ["run-1"]


# --- app-sites: sites_page --------------------------------------------------------------

@pytest.mark.parametrize("combining,allowed", MODES + [(DRON_1, "with the rules")])
def test_an_unpublished_page_is_shown_to_its_owner_only_where_the_engine_lets_them(make_site, combining, allowed):
    site = make_site("app-sites")
    ann = site.user("ann")
    site.create("site_pages", {"id": "p1", "site": "shop", "slug": "draft", "title": "Draft",
                               "html": "<p>secret plans</p>", "is_public": "false", "owner_id": "ann"})
    keep_rules = allowed == "with the rules"
    _set_policy(site, combining=combining, drop=() if keep_rules else [_owner_grants("site_pages")])
    page = site.call("/s/shop/draft", headers=ann, html=True)
    assert (page.status == 200 and b"secret plans" in page.body) is bool(allowed), page.status
