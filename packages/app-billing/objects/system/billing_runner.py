"""system_billing_runner -- close periods, raise invoices, move the ladder.

POST {today?, dry_run?} -- the daily pass that turns subscriptions into
money owed. Three jobs, in this order:

1. **Trials that ended** become active (or move on unpaid, below).
2. **The base fee is billed in advance, usage in arrears** (decision 4,
   owner, 2026-11-30). A period that has begun with its base fee unbilled
   -- a new subscription's first, or the one current when billing moved
   from arrears to advance -- is billed at once (marker
   subscriptions/{id}:{start}:base, number ...-ADV). Each base-fee line is
   stamped with the service period it bills (invoice_lines.service_start/
   service_end); that stamp is how a period's fee is known to be billed,
   and how accrual books defer it. Revenue billed in advance is released
   from Deferred Revenue month by month as it is earned, by this pass, on
   accrual books only.
3. **Periods that closed** raise ONE invoice -- the closed period's rated
   usage plus the NEXT period's base fee, or the usage alone for a
   subscription cancelling at that period's end (cancellation runs to the
   period's end; staff may end one now with a pro-rata credit note,
   action_subscription_credit_unused) -- and advance the subscription's
   dates. Idempotent by provenance:
   generated_from = "subscriptions/{id}:{period_start}", so a biller that
   runs twice, or is re-run after a crash, cannot double-bill. That
   property is not a nicety -- double-billing is the failure customers
   never forgive, and a dedup table would be one more thing to get wrong.
4. **Unpaid invoices age the subscription**: past due beyond a grace
   window moves active -> past_due, and further silence -> suspended.
   Paying restores service, because the ladder must be climbable in both
   directions or a paying customer stays cut off.

What it deliberately does NOT do: cancel anything on its own beyond
suspension, prorate arithmetic inside a line (a plan change closes the
period early and opens a new one -- see the spec), or bill wallet-mode
subscriptions, which have no periodic invoice by definition; their money
moved when the usage did.

Everything downstream is the machinery that already ships: the invoice
gets its portal token, its dunning schedule, its books entry when paid.
The biller's whole job is to decide that money is owed and say so once.

A period is consumed only on a DEFINITE answer. Advancing the dates is
what makes a month disappear for good, so the pass leaves a subscription
on its period -- and says why in its results -- whenever it could not
look: billing_plans, invoices or usage_summaries unreadable, or the plan
the subscription names no longer exists. Each of those used to be read as
an answer ("nothing to bill", "already invoiced", "no usage") and the
month was advanced past, unbilled. Every subscription is also isolated:
one that raises is reported and the rest are still billed, where one bad
row used to abort the whole pass every day.

The dedup marker lives in invoices.generated_from (read_only), not only in
the editable notes: an ordinary edit of a note used to let a re-run bill
the same period twice. Invoices raised before that column existed are
still found by the old notes marker.
"""

import json
import os
from datetime import date, timedelta

import object_billing
import object_ids
import object_records

ACTOR = "system_billing_runner"

DEFAULT_GRACE_DAYS = 7
DEFAULT_SUSPEND_AFTER_DAYS = 30

_UNREADABLE = object()   # "could not look", never an answer


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default):
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and str(row.get("value") or "").strip():
                return row["value"].strip()
    except Exception:
        pass
    return default


def _int(value, default=0):
    try:
        return int(str(value or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _truthy(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _advance(day_iso, period):
    """Same day next month/year, clamped -- the 31st of a 30-day month
    bills on the 30th rather than skipping a cycle."""
    try:
        y, m, d = (int(x) for x in str(day_iso)[:10].split("-"))
    except (ValueError, AttributeError):
        return ""
    if period == "year":
        for day in (d, 28):
            try:
                return date(y + 1, m, day).isoformat()
            except ValueError:
                continue
        return ""
    month = m + 1
    year = y + (1 if month > 12 else 0)
    month = 1 if month > 12 else month
    for day in (d, 30, 29, 28):
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            continue
    return ""


def _is_subscription_invoice(row, marker):
    """True when `row` was raised by this biller for `marker` (an exact
    period marker) or, with a trailing ':', for any period of that
    subscription. generated_from is authoritative; the notes marker is the
    fallback for invoices raised before the column existed."""
    stamped = str(row.get("generated_from") or "")
    if stamped:
        return stamped == marker or (marker.endswith(":") and stamped.startswith(marker))
    return f"[{marker}" in str(row.get("notes") or "")


def _existing_invoice(base, marker):
    """The invoice already raised for this period, None when there is
    none, or _UNREADABLE when invoices could not be read. The caller must
    neither raise a second invoice nor advance the period on _UNREADABLE."""
    try:
        rows = object_records.read_collection_records("invoices", base_dir=base)
    except Exception:
        return _UNREADABLE
    for row in rows:
        if _is_subscription_invoice(row, marker):
            return row
    return None


def _usage_lines(base, subscription, plan, period_start, period_end):
    """Rated overage for the period, from SUMMARIES not raw events.

    Allowances and tiers are properties of a period's total, so this can
    only happen at close -- rating each event as it landed would charge
    the first calls at retail and never apply the included quantity.
    """
    prices = object_billing.parse_prices(plan.get("prices"))
    if not prices:
        return [], 0, [], []
    try:
        rows = object_records.read_collection_records("usage_summaries", base_dir=base)
    except Exception:
        return None   # could not look: billing the base fee alone loses the overage
    mine = [r for r in rows
            if r.get("subscription_id") == subscription.get("id")
            and str(r.get("period_start") or "")[:10] == period_start
            and not _truthy(r.get("invoiced"))]
    rated = object_billing.rate_period(mine, prices)
    return rated["lines"], rated["total_minor"], rated["unpriced"], [r["id"] for r in mine]


def _base_billed(base, subscription_id, period_start):
    """Has this subscription's base fee for the period starting
    `period_start` been billed? True/False, or _UNREADABLE. A base-fee line
    is the only line the biller stamps with service_start (usage is billed
    in arrears for service already delivered), so the question is whether
    any of this subscription's invoices carries one for that day."""
    marker = f"subscriptions/{subscription_id}:"
    try:
        invoices = {row["id"] for row in object_records.read_collection_records(
            "invoices", base_dir=base) if _is_subscription_invoice(row, marker)
            and str(row.get("status") or "") != "void"}
        if not invoices:
            return False
        lines = object_records.read_collection_records("invoice_lines", base_dir=base)
    except Exception:
        return _UNREADABLE
    return any(line.get("invoice_id") in invoices
               and str(line.get("service_start") or "")[:10] == period_start
               for line in lines)


def _write_invoice(base, subscription, *, marker, number, today, lines):
    """One biller invoice with its lines. Each line is
    (description, quantity, unit_minor, amount_minor, service_start, service_end)."""
    total_minor = sum(line[3] for line in lines)
    grace = _int(_setting(base, "billing.invoice_due_days", "14"), 14)
    invoice_id = object_ids.new_uuid4()
    object_records.create_collection_record(
        "invoices",
        {
            "id": invoice_id,
            "number": number,
            "customer_id": subscription.get("customer_id", ""),
            "customer_name": subscription.get("customer_name") or "Customer",
            "customer_email": subscription.get("customer_email", ""),
            "status": "sent",
            "issue_date": today,
            "due_date": (date.fromisoformat(today) + timedelta(days=grace)).isoformat(),
            "subtotal_cents": str(total_minor),
            "total_cents": str(total_minor),
            # generated_from is the marker that makes a re-run a no-op;
            # it is read_only so no ordinary edit can remove it. The note
            # keeps the human-readable copy.
            "generated_from": marker,
            "notes": f"Generated by {ACTOR} [{marker}]",
            "owner_id": subscription.get("owner_id", ""),
        },
        base_dir=base, actor=ACTOR, preserve_read_only=True)
    for description, quantity, unit_minor, amount_minor, start, end in lines:
        row = {"id": object_ids.new_uuid4(), "invoice_id": invoice_id,
               "description": description, "quantity": str(quantity),
               "unit_price_cents": str(unit_minor or 0),
               "line_total_cents": str(amount_minor),
               "owner_id": subscription.get("owner_id", "")}
        if start:
            row["service_start"], row["service_end"] = start, end
        object_records.create_collection_record(
            "invoice_lines", row, base_dir=base, actor=ACTOR, preserve_read_only=True)
    return invoice_id, total_minor


def _base_line(plan, start, end):
    base_minor = _int(plan.get("base_minor"))
    return (f"{plan.get('name') or 'Subscription'} ({start} to {end})", 1, base_minor,
            base_minor, start, end)


def _open_period(base, subscription, plan, period_start, period_end, today):
    """Bill the current period's base fee IN ADVANCE when nothing has
    (decision 4): a new subscription's first period, or the period that was
    current when billing moved from arrears to advance. Idempotent by its
    own marker and by the base-billed check."""
    base_minor = _int(plan.get("base_minor"))
    if base_minor <= 0:
        return None
    billed = _base_billed(base, subscription["id"], period_start)
    if billed is _UNREADABLE:
        return {"error": "invoices unreadable; the period's base fee was not billed in "
                         "advance, left for the next pass", "retry": True}
    if billed:
        return None
    marker = f"subscriptions/{subscription['id']}:{period_start}:base"
    existing = _existing_invoice(base, marker)
    if existing is _UNREADABLE:
        return {"error": "invoices unreadable; not risking a second invoice",
                "marker": marker, "retry": True}
    if existing:
        return None
    invoice_id, total = _write_invoice(
        base, subscription, marker=marker, today=today,
        number=f"SUB-{str(subscription['id'])[:8]}-{period_start[:7]}-ADV",
        lines=[_base_line(plan, period_start, period_end)])
    return {"invoice_id": invoice_id, "billed_in_advance": period_start,
            "amount_minor": total, "base_minor": total, "usage_minor": 0}


def _raise_invoice(base, subscription, plan, period_start, period_end, today,
                   next_period=None):
    """One invoice at the close of a period: that period's rated usage (in
    ARREARS -- it has been used) plus the NEXT period's base fee (in ADVANCE
    -- decision 4, owner, 2026-11-30), unless the subscription is cancelling
    at this period's end, in which case only the usage."""
    marker = f"subscriptions/{subscription['id']}:{period_start}"
    existing = _existing_invoice(base, marker)
    if existing is _UNREADABLE:
        return {"error": "invoices unreadable; not risking a second invoice, "
                         "period left open for the next pass",
                "marker": marker, "retry": True}
    if existing:
        return {"skipped": "already invoiced", "marker": marker}

    usage = _usage_lines(base, subscription, plan, period_start, period_end)
    if usage is None:
        return {"error": "usage_summaries unreadable; period left open for "
                         "the next pass", "marker": marker, "retry": True}
    usage_lines, usage_minor, unpriced, summary_ids = usage
    lines = []
    base_minor = 0
    if next_period is not None and _int(plan.get("base_minor")) > 0:
        billed = _base_billed(base, subscription["id"], next_period[0])
        if billed is _UNREADABLE:
            return {"error": "invoices unreadable; period left open for the next pass",
                    "marker": marker, "retry": True}
        if not billed:
            lines.append(_base_line(plan, *next_period))
            base_minor = lines[-1][3]
    for line in usage_lines:
        # The line says what was used, what the plan included, and what
        # the overage cost -- a bill a customer can check rather than
        # a single opaque "usage" figure they can only dispute.
        lines.append((f"{line['metric']}: {line['quantity']} used, "
                      f"{line['included']} included, {line['overage']} billable",
                      line["overage"], line["unit_minor"], line["amount_minor"], "", ""))
    if base_minor <= 0 and usage_minor <= 0:
        return {"skipped": "nothing to bill for this period",
                **({"unpriced_metrics": unpriced} if unpriced else {})}
    number = f"SUB-{str(subscription['id'])[:8]}-{period_start[:7]}"
    try:
        invoice_id, total_minor = _write_invoice(
            base, subscription, marker=marker, number=number, today=today, lines=lines)
        for summary_id in summary_ids:
            object_records.update_collection_record(
                "usage_summaries", summary_id, {"invoiced": "true"},
                base_dir=base, actor=ACTOR)
    except Exception as exc:
        return {"warning": f"invoice not fully written: {str(exc)[:100]}"}
    return {"invoice_id": invoice_id, "number": number, "amount_minor": total_minor,
            "base_minor": base_minor, "usage_minor": usage_minor,
            **({"base_for": next_period[0]} if base_minor else {}),
            **({"unpriced_metrics": unpriced} if unpriced else {})}


def _release_deferred(base, today):
    """Accrual books: release revenue billed in advance as it is earned,
    one installment per service month (decision 4). Each base-fee line whose
    invoice was booked with a Deferred Revenue part is released in n parts
    over its service period (n = its months, at least 1), part k due on the
    service start advanced k months (the last on service_end), amount
    half-up(total*k/n) - half-up(total*(k-1)/n), so the parts add up to the
    line exactly. Idempotent by provenance invoice_lines/<id>:released:<k>."""
    if _setting(base, "payments.accounting_basis", "cash") != "accrual":
        return []
    deferred = _setting(base, "payments.journal.deferred_revenue_account", "")
    revenue = _setting(base, "payments.journal.revenue_account", "")
    if not deferred or not revenue:
        return []
    try:
        import object_finance
        invoices = {row["id"]: row for row in object_records.read_collection_records(
            "invoices", base_dir=base)}
        lines = object_records.read_collection_records("invoice_lines", base_dir=base)
        deferring = {row.get("journal_id") for row in object_records.read_collection_records(
            "fin_journal_lines", base_dir=base)
            if row.get("account_id") == deferred and _int(row.get("credit_cents")) > 0}
    except Exception:
        return []
    out = []
    for line in lines:
        start = str(line.get("service_start") or "")[:10]
        end = str(line.get("service_end") or "")[:10]
        invoice = invoices.get(line.get("invoice_id"))
        if not start or not end or invoice is None or invoice.get("status") == "void":
            continue
        issued = object_finance.find_journal_by_provenance(
            base, f"invoices/{invoice['id']}:issued")
        if not issued or issued.get("id") not in deferring:
            # Only revenue that was booked as deferred is released.
            continue
        total = _int(line.get("line_total_cents"))
        dues = []
        step = start
        while True:
            step = _advance(step, "month")
            if not step or step >= end:
                dues.append(end)
                break
            dues.append(step)
            if len(dues) > 120:
                break
        n = len(dues)
        for k, due in enumerate(dues, start=1):
            if due > today:
                break
            amount = _half_up(total * k, n) - _half_up(total * (k - 1), n)
            if amount <= 0:
                continue
            result = object_finance.compose_posted_journal(
                base, generated_from=f"invoice_lines/{line['id']}:released:{k}",
                date=due, description=(f"Revenue earned: {line.get('description') or ''} "
                                       f"({k} of {n})"),
                lines=[{"account_id": deferred, "debit_cents": amount, "credit_cents": 0},
                       {"account_id": revenue, "debit_cents": 0, "credit_cents": amount}],
                owner_id=invoice.get("owner_id", ""), entity_id=invoice.get("entity_id", ""),
                actor=ACTOR)
            if result.get("journal_id") and not result.get("skipped"):
                out.append({"line": line["id"], "released": amount, "part": k, "of": n})
    return out


def _half_up(numerator, denominator):
    return (2 * numerator + denominator) // (2 * denominator)
def _unpaid_days(base, subscription, today):
    """Days past due of the oldest unpaid invoice for this subscriber. Only
    an invoice that still owes something counts (status follows the money:
    sent, partial, overdue)."""
    worst = 0
    marker = f"subscriptions/{subscription['id']}:"
    try:
        rows = object_records.read_collection_records("invoices", base_dir=base)
    except Exception:
        return 0
    for row in rows:
        if not _is_subscription_invoice(row, marker):
            continue
        if row.get("status") not in ("sent", "partial", "overdue"):
            continue
        due = str(row.get("due_date") or "")[:10]
        if not due or due >= today:
            continue
        try:
            days = (date.fromisoformat(today) - date.fromisoformat(due)).days
        except ValueError:
            continue
        worst = max(worst, days)
    return worst


def _close_period(base, sub, plan, period_start, period_end, today):
    """Raise the period's invoice, then advance -- only on a definite answer.

    Returns (outcome, invoiced, advanced). `plan` is None when billing_plans
    could not be read, {} when the plan the subscription names is gone."""
    if plan is None:
        return ({"error": "billing_plans unreadable; period left open for the "
                          "next pass", "retry": True}, 0, 0)
    if not plan:
        return ({"error": f"plan {sub.get('plan_id')!r} not found; period left "
                          "open until the subscription names a plan that exists"},
                0, 0)
    next_end = _advance(period_end, plan.get("period") or "month")
    if not next_end:
        return {"warning": "could not compute the next period"}, 0, 0
    # Cancellation runs to the period's end: the period was paid in
    # advance, so the closing invoice carries only its usage and no next
    # base fee (decision 4).
    next_period = None if _truthy(sub.get("cancel_at_period_end")) else (period_end, next_end)
    outcome = _raise_invoice(base, sub, plan, period_start, period_end, today,
                             next_period=next_period)
    invoiced = 1 if outcome.get("invoice_id") else 0
    if outcome.get("error"):
        return outcome, invoiced, 0
    object_records.update_collection_record(
        "subscriptions", sub["id"],
        {"current_period_start": period_end, "current_period_end": next_end},
        base_dir=base, actor=ACTOR)
    return outcome, invoiced, 1


def _bill_subscription(base, sub, plans, today, dry_run, grace, suspend_after):
    """One subscription's jobs. Returns (results, invoiced, advanced,
    status_moves)."""
    results = []
    invoiced = advanced = laddered = 0
    sub_id = sub.get("id")
    status = sub.get("status") or "trialing"
    if status == "canceled":
        return results, 0, 0, 0
    plan = None if plans is None else (plans.get(sub.get("plan_id")) or {})
    mode = sub.get("billing_mode") or "subscription"

    # 1. trial expiry
    trial_end = str(sub.get("trial_ends_on") or "")[:10]
    if status == "trialing" and trial_end and trial_end <= today:
        if not dry_run:
            object_records.update_collection_record(
                "subscriptions", sub_id, {"status": "active"},
                base_dir=base, actor=ACTOR)
        status = "active"
        laddered += 1
        results.append({"subscription": sub_id, "trial_ended": trial_end})

    billable = mode in ("subscription", "hybrid") and status in ("active", "past_due")
    period_start = str(sub.get("current_period_start") or "")[:10]
    period_end = str(sub.get("current_period_end") or "")[:10]

    # 2. the base fee is billed IN ADVANCE (decision 4): a period that has
    #    begun with its base fee unbilled -- a new subscription's first, or
    #    the one current when billing moved from arrears -- is billed now.
    #    Later periods' base fees ride on the invoice that closes the one
    #    before. A subscription cancelling at period end is not billed for
    #    a period it will not have.
    if (billable and plan and period_start and period_end and period_start <= today
            and not dry_run):
        opened = _open_period(base, sub, plan, period_start, period_end, today)
        if opened:
            results.append({"subscription": sub_id, **opened})
            invoiced += 1 if opened.get("invoice_id") else 0

    # 3. close the period -- wallet mode never gets a periodic invoice,
    #    because its money already moved when the usage did.
    if billable and period_end and period_end <= today:
        period_start = period_start or period_end
        if dry_run:
            results.append({"subscription": sub_id, "would_invoice_period": period_start})
        else:
            outcome, did_invoice, did_advance = _close_period(
                base, sub, plan, period_start, period_end, today)
            results.append({"subscription": sub_id, **outcome})
            invoiced += did_invoice
            advanced += did_advance
            if did_advance and _truthy(sub.get("cancel_at_period_end")):
                object_records.update_collection_record(
                    "subscriptions", sub_id, {"status": "canceled"},
                    base_dir=base, actor=ACTOR)
                results.append({"subscription": sub_id,
                                "canceled": "at period end, as requested"})
                return results, invoiced, advanced, laddered

    # 4. the ladder: unpaid invoices age the subscription
    overdue_days = _unpaid_days(base, sub, today)
    if not dry_run and overdue_days:
        if status == "active" and overdue_days > grace:
            object_records.update_collection_record(
                "subscriptions", sub_id, {"status": "past_due"},
                base_dir=base, actor=ACTOR)
            laddered += 1
            results.append({"subscription": sub_id, "past_due_after_days": overdue_days})
        elif status == "past_due" and overdue_days > suspend_after:
            object_records.update_collection_record(
                "subscriptions", sub_id, {"status": "suspended"},
                base_dir=base, actor=ACTOR)
            laddered += 1
            results.append({"subscription": sub_id, "suspended_after_days": overdue_days})
    return results, invoiced, advanced, laddered

def POST(request):
    base = _base_dir()
    today = str(request.get("today") or date.today().isoformat())
    dry_run = _truthy(request.get("dry_run"))

    try:
        subscriptions = object_records.read_collection_records("subscriptions", base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "billing not installed (subscriptions absent)"}
    try:
        plans = {p["id"]: p for p in
                 object_records.read_collection_records("billing_plans", base_dir=base)}
    except Exception:
        plans = None   # could not look -- NOT "every plan is missing"

    grace = _int(_setting(base, "billing.past_due_grace_days", DEFAULT_GRACE_DAYS),
                 DEFAULT_GRACE_DAYS)
    suspend_after = _int(_setting(base, "billing.suspend_after_days",
                                  DEFAULT_SUSPEND_AFTER_DAYS), DEFAULT_SUSPEND_AFTER_DAYS)

    invoiced = advanced = laddered = 0
    results = []
    for sub in subscriptions:
        try:
            sub_results, did_invoice, did_advance, did_ladder = _bill_subscription(
                base, sub, plans, today, dry_run, grace, suspend_after)
        except Exception as exc:  # noqa: BLE001 -- one bad row must not stop the rest
            results.append({"subscription": sub.get("id"),
                            "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            continue
        results.extend(sub_results)
        invoiced += did_invoice
        advanced += did_advance
        laddered += did_ladder

    out = {"ok": True, "today": today, "invoiced": invoiced, "advanced": advanced,
           "status_moves": laddered, "results": results}
    if not dry_run:
        released = _release_deferred(base, today)
        if released:
            out["revenue_released"] = released
    return out
