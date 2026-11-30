"""Decision 4 (owner, 2026-11-30): subscriptions bill the base fee in advance
and usage in arrears; cash basis recognises revenue on receipt, accrual
posts what is billed in advance to Deferred Revenue and releases it monthly;
cancellation runs to the period's end, and staff may instead end it now
with a pro-rata credit note; usage is bucketed by when it occurred.

The biller's invoices and the rollup are pinned in tests/test_billing_runner.py,
tests/test_usage_metering.py and tests/test_findings_handlers.py (M10, M11).
This file holds the books and the staff credit.
"""

import pytest

from scripts.try_package import Sandbox
from test_findings_handlers import BILLING_PACKAGES, _plan, _subscribe, _usage_event
from test_findings_handlers import env  # noqa: F401 -- the isolated install fixture

import object_records


def _accrual(env):
    env.install(*BILLING_PACKAGES)
    _plan(env, "plan-pro")
    for account_id, kind in (("acct-cash", "asset"), ("acct-ar", "asset"),
                             ("acct-rev", "income"), ("acct-deferred", "liability")):
        env.create("fin_accounts", {"id": account_id, "name": account_id, "code": account_id,
                                    "account_type": kind, "owner_id": "dan"})
    for key, value in (("payments.accounting_basis", "accrual"),
                       ("payments.journal.cash_account", "acct-cash"),
                       ("payments.journal.receivable_account", "acct-ar"),
                       ("payments.journal.revenue_account", "acct-rev"),
                       ("payments.journal.deferred_revenue_account", "acct-deferred")):
        env.setting(key, value)


def _balances(env):
    out = {}
    for line in env.rows("fin_journal_lines"):
        net = int(line["credit_cents"] or 0) - int(line["debit_cents"] or 0)
        out[line["account_id"]] = out.get(line["account_id"], 0) + net
    return {k: v for k, v in out.items() if v}


def test_accrual_books_a_fee_billed_in_advance_as_deferred_and_releases_it_when_earned(env):
    """June's 49.00 billed on 1 June is a debt the customer owes and a
    month of service the shop owes: Deferred Revenue, not revenue. It is
    earned when June ends, and released then -- once, however often the
    biller runs."""
    _accrual(env)
    _subscribe(env, "sub-a")
    env.start_change_dispatch()
    env.run("system_billing_runner", today="2026-06-01")
    env.replay()
    assert _balances(env) == {"acct-ar": -4900, "acct-deferred": 4900}

    env.run("system_billing_runner", today="2026-06-15")
    assert _balances(env) == {"acct-ar": -4900, "acct-deferred": 4900}

    env.run("system_billing_runner", today="2026-06-30")
    env.replay()
    # June released to revenue; July billed (on the June close) and deferred.
    env.run("system_billing_runner", today="2026-06-30")
    assert _balances(env) == {"acct-ar": -9800, "acct-rev": 4900, "acct-deferred": 4900}


def test_accrual_without_a_deferred_revenue_account_books_nothing_and_says_so(env):
    _accrual(env)
    object_records.update_collection_record(
        "app_settings", next(r["id"] for r in env.rows("app_settings")
                             if r["key"] == "payments.journal.deferred_revenue_account"),
        {"value": " "}, base_dir=env.data_dir)
    _subscribe(env, "sub-a")
    env.run("system_billing_runner", today="2026-06-01")
    invoice = env.rows("invoices")[0]
    result = env.run("system_books", "EVENT", event="invoices.record.created",
                     collection="invoices", record_id=invoice["id"], action="create")
    assert result["ok"] is False
    assert result["needs_settings"] == ["payments.journal.deferred_revenue_account"]
    assert env.rows("fin_journals") == []


def test_late_usage_for_a_period_already_billed_is_left_visible_not_moved(env):
    """Bucketing by when usage occurred means a June event folded after
    June was invoiced belongs to an invoice already sent. How to bill it is
    not decided, so it is reported and left unrated -- never quietly added
    to a closed bill or counted against July."""
    env.install(*BILLING_PACKAGES)
    _plan(env, "plan-pro")
    _subscribe(env, "sub-u", start="2026-06-01", end="2026-06-30")
    _usage_event(env, "e1", 7, "2026-06-10T10:00:00Z")
    env.run("system_usage_rollup", today="2026-06-20")
    env.run("system_billing_runner", today="2026-06-30")
    # June's usage was billed on its invoice (a priced plan marks the
    # summary; this plan prices nothing, so it is marked as the biller would).
    [june] = env.rows("usage_summaries")
    env.update("usage_summaries", june["id"], {"invoiced": "true"})
    _usage_event(env, "late", 5, "2026-06-29T23:00:00Z")
    folded = env.run("system_usage_rollup", today="2026-07-02")
    assert folded["late_for_invoiced_period"] == [
        {"subscription": "sub-u", "metric": "api_calls", "period_start": "2026-06-01",
         "events": 1}]
    assert env.get("usage_events", "late")["rated"] == "false"
    assert [(r["period_start"], r["quantity"]) for r in env.rows("usage_summaries")] == [
        ("2026-06-01", "7")]


# --- staff end a subscription early with a pro-rata credit -----------------------


@pytest.fixture()
def billing_box():
    with Sandbox(["app-billing", "app-settings"]) as box:
        box.add_user("mo", roles=["manager"])
        box.add_user("cust")
        object_records.create_collection_record("billing_plans", {
            "id": "plan-pro", "name": "Pro", "code": "pro", "period": "month",
            "base_minor": "3000", "is_active": "true", "owner_id": "mo"},
            base_dir=box.data_dir)
        object_records.create_collection_record("subscriptions", {
            "id": "sub-c", "customer_name": "Cust", "plan_id": "plan-pro",
            "billing_mode": "subscription", "status": "active",
            "current_period_start": "2026-06-01", "current_period_end": "2026-07-01",
            "owner_id": "cust"}, base_dir=box.data_dir)
        yield box


def _credit(box, user, **payload):
    return box.call(user, "POST", "/objects/action_subscription_credit_unused",
                    {"subscription_id": "sub-c", **payload})


def test_staff_end_a_subscription_now_with_a_pro_rata_credit_note(billing_box):
    """30.00 billed in advance for June (30 days); ended on the 21st, the
    10 unused days are credited: 10.00, against the June invoice, applied
    at once. The subscriber's own cancel runs to the period's end and
    credits nothing."""
    import object_execution
    import python_object_runtime
    object_execution.execute_object(
        python_object_runtime.PythonObjectRuntime(base_dir=billing_box.data_dir),
        object_execution.ObjectExecutionRequest(
            "system_billing_runner", method="POST", payload={"today": "2026-06-01"}),
        roots=[billing_box.objects_dir])
    [june] = object_records.read_collection_records("invoices", base_dir=billing_box.data_dir)
    assert june["total_cents"] == "3000"

    status, body = _credit(billing_box, "cust", as_of="2026-06-21")
    assert status == 403, body
    status, body = _credit(billing_box, "mo", as_of="2026-06-21", reason="moved abroad")
    assert status == 200, body
    assert (body["amount_cents"], body["unused_days"], body["period_days"]) == (1000, 10, 30)
    june = object_records.get_collection_record("invoices", june["id"],
                                                base_dir=billing_box.data_dir)
    assert (june["credited_cents"], june["balance_due_cents"]) == ("1000", "2000")
    sub = object_records.get_collection_record("subscriptions", "sub-c",
                                               base_dir=billing_box.data_dir)
    assert sub["status"] == "canceled"
    status, body = _credit(billing_box, "mo", as_of="2026-06-22")
    assert status == 409, body


def test_a_period_not_billed_in_advance_has_nothing_to_credit(billing_box):
    status, body = _credit(billing_box, "mo", as_of="2026-06-21")
    assert status == 409 and "not billed in advance" in body["error"], body
