"""system_books -- HANDLES payments/refunds/invoices writes; composes journal
entries (the books spine, plan/books-spine-spec.md).

The billing ledger's reaction layer: when money moves operationally, the
matching double-entry lands in fin_journals -- posted, provenance-stamped,
idempotent. Placement per docs/logic-decisions.md #6: this is a REACTION
(post-commit, best-effort, never blocks or fails the source write), so it
lives in an event handler, not a hook.

Basis and account mapping are configuration (app_settings):
  payments.accounting_basis           cash (default) | accrual
  payments.journal.cash_account       fin_accounts id
  payments.journal.receivable_account fin_accounts id (accrual)
  payments.journal.revenue_account    fin_accounts id
  payments.journal.tax_account        fin_accounts id (Sales Tax Payable)

Tax posts to Sales Tax Payable, never to revenue (decision 2, owner,
2026-11-30). Accrual: an issued invoice is DR receivable (total) / CR
revenue (total - tax) / CR tax (tax). Cash: each payment carries its pro-rata
share of the invoice's stamped tax (half-up), and a refund or bounce takes
its share back (a refund paying out a credit note at the credit note's own
rate). A sale that carries tax with no tax account set is NOT booked: the
result names the setting, rather than booking tax as revenue.
Soft dependency: missing fin_journals collection or unmapped accounts ->
skip with a reason in the result; billing works without books.

Idempotency by provenance: every composed journal stamps generated_from
("payments/{id}", "refunds/{id}", "payments/{id}:bounced",
"invoices/{id}:issued", "invoices/{id}:credited" for a credit note, which
reverses revenue and tax at its own stamped rate and cancels receivable);
an existing stamp means a replayed event composes
nothing. Entries are balanced BY CONSTRUCTION (one amount, two lines) and
this composer re-verifies before posting -- note: direct object_records
writes bypass the HTTP-only balance hook, so the composer carries its own
check; the hook remains the gate for human entries.
"""

import os
from decimal import ROUND_HALF_UP, Decimal

import object_finance
import object_records

HANDLES = [
    "payments.record.created",
    "payments.record.updated",
    "refunds.record.created",
    "invoices.record.created",
    "invoices.record.updated",
]

ACTOR = "system_books"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and row.get("value"):
                return row["value"].strip()
    except Exception:
        pass
    return default


def _books_ready(base):
    try:
        object_records.read_collection_records("fin_journals", base_dir=base)
        object_records.read_collection_records("fin_journal_lines", base_dir=base)
    except Exception:
        return False
    return True


def _compose(base, *, generated_from, date, description, debit_account,
             credit_account, amount_cents, owner_id, entity_id="", kind="standard",
             tax_cents=0, tax_account="", tax_side="credit"):
    """One balanced entry: DR debit_account / CR credit_account, posted --
    with the tax part of the amount, when there is one, on the Sales Tax
    Payable account instead (decision 2, 2026-11-30: tax posts to Sales Tax
    Payable, not to revenue). `tax_side` says which side the tax line is
    on: "credit" when the revenue side is credited (a sale, a payment on
    cash basis), "debit" when it is debited (a refund, a bounce, a credit
    note).

    Mechanics live in object_finance.compose_posted_journal (the shared
    composer this module's hand-rolled version was extracted into).
    """
    if amount_cents <= 0:
        return {"ok": True, "skipped": "zero amount"}
    tax_cents = max(0, min(int(tax_cents or 0), amount_cents))
    debit_lines = [{"account_id": debit_account, "debit_cents": amount_cents, "credit_cents": 0}]
    credit_lines = [{"account_id": credit_account, "debit_cents": 0, "credit_cents": amount_cents}]
    if tax_cents and tax_side == "credit":
        credit_lines = [
            {"account_id": credit_account, "debit_cents": 0,
             "credit_cents": amount_cents - tax_cents},
            {"account_id": tax_account, "debit_cents": 0, "credit_cents": tax_cents,
             "memo": "Sales tax"}]
    elif tax_cents:
        debit_lines = [
            {"account_id": debit_account, "debit_cents": amount_cents - tax_cents,
             "credit_cents": 0},
            {"account_id": tax_account, "debit_cents": tax_cents, "credit_cents": 0,
             "memo": "Sales tax"}]
    return object_finance.compose_posted_journal(
        base,
        generated_from=generated_from,
        date=date,
        description=description,
        lines=[line for line in debit_lines + credit_lines
               if line["debit_cents"] or line["credit_cents"]],
        owner_id=owner_id,
        entity_id=entity_id,
        kind=kind,
        actor=ACTOR,
    )


def tax_share(amount_cents, invoice):
    """The tax part of `amount_cents` of money received on (or returned
    against) an invoice: its share of the invoice's stamped tax, pro rata,
    rounded half-up. On cash basis revenue and tax are recognised when the
    money arrives, so each payment carries its share; never more than the
    invoice's tax."""
    try:
        total = int(invoice.get("total_cents") or 0)
        tax = int(invoice.get("tax_cents") or 0)
    except (TypeError, ValueError):
        return 0
    if total <= 0 or tax <= 0 or amount_cents <= 0:
        return 0
    share = (Decimal(amount_cents) * Decimal(tax) / Decimal(total)).to_integral_value(
        rounding=ROUND_HALF_UP)
    return min(int(share), tax, amount_cents)


def _needs_tax_account(record_label, tax, tax_account):
    if tax and not tax_account:
        return {"ok": False, "skipped": "tax account unconfigured",
                "needs_settings": ["payments.journal.tax_account"],
                "error": (f"{record_label} carries {tax} of sales tax and was not booked: set "
                          f"payments.journal.tax_account in app_settings to the Sales Tax "
                          f"Payable account, so tax is not booked as revenue.")}
    return None


def _get(base, collection, record_id):
    try:
        return object_records.get_collection_record(collection, record_id, base_dir=base)
    except Exception:
        return None


def EVENT(request):
    """request = {"event","collection","record_id","action"} (no body --
    refetch post-commit). Best-effort: every failure returns a reason, never
    raises into the dispatcher."""
    collection = str(request.get("collection") or "")
    record_id = str(request.get("record_id") or "")
    # The dispatcher's payload carries the RAW action ("create"); the event
    # NAME uses the participle ("...record.created"). Accept both.
    action = str(request.get("action") or "")
    action = {"create": "created", "update": "updated", "delete": "deleted"}.get(action, action)
    if not record_id:
        return {"ok": True, "skipped": "no record id"}

    base = _base_dir()
    if not _books_ready(base):
        return {"ok": True, "skipped": "books not installed (fin_journals absent)"}

    basis = _setting(base, "payments.accounting_basis", "cash")
    cash = _setting(base, "payments.journal.cash_account")
    receivable = _setting(base, "payments.journal.receivable_account")
    revenue = _setting(base, "payments.journal.revenue_account")
    tax_account = _setting(base, "payments.journal.tax_account")

    try:
        if collection == "payments":
            payment = _get(base, "payments", record_id)
            if payment is None:
                return {"ok": True, "skipped": "payment gone"}
            invoice = _get(base, "invoices", payment.get("invoice_id", "")) or {}
            amount = int(payment.get("amount_cents") or 0)
            entity = invoice.get("entity_id", "")
            counter = receivable if basis == "accrual" else revenue
            if not cash or not counter:
                return {"ok": True, "skipped": "accounts unconfigured"}
            # Cash basis recognises revenue -- and the tax in it -- when the
            # money arrives; accrual already did at issue.
            tax = tax_share(amount, invoice) if basis != "accrual" else 0
            if action == "created" and (payment.get("status") or "received") == "received":
                refusal = _needs_tax_account(f"Payment {record_id}", tax, tax_account)
                if refusal:
                    return refusal
                return _compose(
                    base, generated_from=f"payments/{record_id}",
                    date=payment.get("received_on"),
                    description=f"Payment {payment.get('reference') or record_id} "
                                f"for {invoice.get('number') or payment.get('invoice_id')}",
                    debit_account=cash, credit_account=counter,
                    amount_cents=amount, owner_id=payment.get("owner_id"),
                    entity_id=entity, tax_cents=tax, tax_account=tax_account,
                )
            if action == "updated" and payment.get("status") == "bounced":
                original = object_finance.find_journal_by_provenance(base, f"payments/{record_id}")
                if original is None:
                    return {"ok": True, "skipped": "no original entry to reverse"}
                # Reverse exactly what the receipt booked: its tax line, if
                # it had one, comes back off Sales Tax Payable.
                booked_tax = _booked_tax(base, original, tax_account)
                return _compose(
                    base, generated_from=f"payments/{record_id}:bounced",
                    date=payment.get("received_on"),
                    description=f"Bounce reversal of payment {record_id}",
                    debit_account=counter, credit_account=cash,
                    amount_cents=amount, owner_id=payment.get("owner_id"),
                    entity_id=entity, kind="reversing",
                    tax_cents=booked_tax, tax_account=tax_account, tax_side="debit",
                )
            return {"ok": True, "skipped": "no entry for this payment event"}

        if collection == "refunds" and action == "created":
            refund = _get(base, "refunds", record_id)
            if refund is None:
                return {"ok": True, "skipped": "refund gone"}
            invoice = _get(base, "invoices", refund.get("invoice_id", "")) or {}
            counter = receivable if basis == "accrual" else revenue
            if not cash or not counter:
                # Loud (Corner Cup): money went back to a customer and the
                # books, which are installed, recorded nothing. Name what
                # to set; the refund itself stands.
                needed = [key for key, value in (
                    ("payments.journal.cash_account", cash),
                    ("payments.journal.receivable_account" if basis == "accrual"
                     else "payments.journal.revenue_account", counter)) if not value]
                return {"ok": False, "skipped": "accounts unconfigured",
                        "needs_settings": needed,
                        "error": (f"Refund {record_id} was not booked: set "
                                  f"{' and '.join(needed)} in app_settings to accounts in "
                                  f"the chart of accounts.")}
            amount = int(refund.get("amount_cents") or 0)
            tax = 0
            if basis != "accrual":
                # The tax given back is the tax in what is given back: at
                # the credit note's own rate when the refund pays one out
                # (never recalculated after issue), else the invoice's.
                note = _get(base, "invoices", refund.get("credit_note_id", "")) \
                    if refund.get("credit_note_id") else None
                tax = tax_share(amount, note or invoice)
            refusal = _needs_tax_account(f"Refund {record_id}", tax, tax_account)
            if refusal:
                return refusal
            return _compose(
                base, generated_from=f"refunds/{record_id}",
                date=refund.get("refunded_on"),
                description=f"Refund on payment {refund.get('payment_id')}",
                debit_account=counter, credit_account=cash,
                amount_cents=amount,
                owner_id=refund.get("owner_id"),
                entity_id=invoice.get("entity_id", ""),
                tax_cents=tax, tax_account=tax_account, tax_side="debit",
            )

        if collection == "invoices":
            if basis != "accrual":
                # Cash basis: revenue and tax move with the money. A credit
                # note moves no money; the refund that pays one out is
                # booked (at the credit note's rate) when it is recorded.
                return {"ok": True, "skipped": "cash basis: no issue entry"}
            invoice = _get(base, "invoices", record_id)
            doc_type = (invoice or {}).get("doc_type") or "invoice"
            if invoice is None or invoice.get("status") in ("", "draft", "void") or \
                    doc_type not in ("invoice", "credit_note"):
                return {"ok": True, "skipped": "not an issued invoice or credit note"}
            if doc_type == "invoice" and invoice.get("status") != "sent":
                return {"ok": True, "skipped": "not an issued invoice"}
            if not receivable or not revenue:
                return {"ok": True, "skipped": "accounts unconfigured"}
            tax = int(invoice.get("tax_cents") or 0)
            label = ("Credit note" if doc_type == "credit_note" else "Invoice")
            refusal = _needs_tax_account(f"{label} {invoice.get('number') or record_id}",
                                         tax, tax_account)
            if refusal:
                return refusal
            if doc_type == "credit_note":
                # A credit note reverses revenue and tax at the ORIGINAL
                # rate -- the tax stamped on it, never recalculated -- and
                # cancels that much receivable (decision 1: a debt is
                # cancelled only by a credit note). It was never journaled,
                # so an accrual book kept the credited sale as revenue and
                # the customer's balance as owed.
                return _compose(
                    base, generated_from=f"invoices/{record_id}:credited",
                    date=invoice.get("issue_date"),
                    description=(f"Credit note {invoice.get('number') or record_id}"
                                 + (f" against {invoice.get('credits_invoice_id')}"
                                    if invoice.get("credits_invoice_id") else "")),
                    debit_account=revenue, credit_account=receivable,
                    amount_cents=int(invoice.get("total_cents") or 0),
                    owner_id=invoice.get("owner_id"),
                    entity_id=invoice.get("entity_id", ""),
                    tax_cents=tax, tax_account=tax_account, tax_side="debit",
                )
            deferred = _billed_in_advance(base, invoice)
            if deferred:
                # Decision 4 (2026-11-30): a subscription's base fee is
                # billed in advance; on accrual books what is billed before
                # the service is delivered is Deferred Revenue, released
                # month by month as it is earned (system_billing_runner).
                deferred_account = _setting(base, "payments.journal.deferred_revenue_account")
                if not deferred_account:
                    return {"ok": False, "skipped": "deferred revenue account unconfigured",
                            "needs_settings": ["payments.journal.deferred_revenue_account"],
                            "error": (f"Invoice {invoice.get('number') or record_id} bills "
                                      f"{deferred} in advance and was not booked: set "
                                      f"payments.journal.deferred_revenue_account in "
                                      f"app_settings, so revenue not yet earned is not "
                                      f"booked as earned.")}
                total = int(invoice.get("total_cents") or 0)
                earned = total - tax - deferred
                lines = [{"account_id": receivable, "debit_cents": total, "credit_cents": 0},
                         {"account_id": revenue, "debit_cents": 0, "credit_cents": earned},
                         {"account_id": deferred_account, "debit_cents": 0,
                          "credit_cents": deferred, "memo": "Billed in advance"},
                         {"account_id": tax_account, "debit_cents": 0, "credit_cents": tax,
                          "memo": "Sales tax"}]
                return object_finance.compose_posted_journal(
                    base, generated_from=f"invoices/{record_id}:issued",
                    date=invoice.get("issue_date"),
                    description=f"Invoice {invoice.get('number') or record_id} issued",
                    lines=[line for line in lines if line["debit_cents"] or line["credit_cents"]],
                    owner_id=invoice.get("owner_id"), entity_id=invoice.get("entity_id", ""),
                    actor=ACTOR)
            return _compose(
                base, generated_from=f"invoices/{record_id}:issued",
                date=invoice.get("issue_date"),
                description=f"Invoice {invoice.get('number') or record_id} issued",
                debit_account=receivable, credit_account=revenue,
                amount_cents=int(invoice.get("total_cents") or 0),
                owner_id=invoice.get("owner_id"),
                entity_id=invoice.get("entity_id", ""),
                tax_cents=tax, tax_account=tax_account,
            )
    except Exception as exc:  # never break the dispatcher
        return {"ok": False, "error": str(exc)[:200]}
    return {"ok": True, "skipped": "unhandled event"}


def _billed_in_advance(base, invoice):
    """The part of an invoice that bills service not yet delivered when it
    is issued: its lines whose service period ends after the issue date
    (invoice_lines.service_start/service_end, stamped by the subscription
    biller). 0 for goods and one-off work, which carry no service period."""
    issued = str(invoice.get("issue_date") or "")[:10]
    try:
        lines = object_records.read_collection_records("invoice_lines", base_dir=base)
    except Exception:
        return 0
    return sum(int(line.get("line_total_cents") or 0) for line in lines
               if line.get("invoice_id") == invoice.get("id")
               and str(line.get("service_end") or "")[:10] > issued
               and str(line.get("service_start") or ""))


def _booked_tax(base, journal_id, tax_account):
    """The tax a composed journal credited to the tax account, so its
    reversal takes back exactly that."""
    if not tax_account:
        return 0
    try:
        lines = object_records.read_collection_records("fin_journal_lines", base_dir=base)
    except Exception:
        return 0
    journal_id = journal_id.get("id") if isinstance(journal_id, dict) else journal_id
    return sum(int(line.get("credit_cents") or 0) for line in lines
               if line.get("journal_id") == journal_id
               and line.get("account_id") == tax_account)