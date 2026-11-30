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
Soft dependency: missing fin_journals collection or unmapped accounts ->
skip with a reason in the result; billing works without books.

Idempotency by provenance: every composed journal stamps generated_from
("payments/{id}", "refunds/{id}", "payments/{id}:bounced",
"invoices/{id}:issued"); an existing stamp means a replayed event composes
nothing. Entries are balanced BY CONSTRUCTION (one amount, two lines) and
this composer re-verifies before posting -- note: direct object_records
writes bypass the HTTP-only balance hook, so the composer carries its own
check; the hook remains the gate for human entries.
"""

import os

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
             credit_account, amount_cents, owner_id, entity_id="", kind="standard"):
    """One balanced entry: DR debit_account / CR credit_account, posted.

    Mechanics live in object_finance.compose_posted_journal (the shared
    composer this module's hand-rolled version was extracted into); this
    wrapper keeps the two-line one-amount policy shape the payment/refund/
    bounce/issue entries all share.
    """
    if amount_cents <= 0:
        return {"ok": True, "skipped": "zero amount"}
    return object_finance.compose_posted_journal(
        base,
        generated_from=generated_from,
        date=date,
        description=description,
        lines=[
            {"account_id": debit_account, "debit_cents": amount_cents, "credit_cents": 0},
            {"account_id": credit_account, "debit_cents": 0, "credit_cents": amount_cents},
        ],
        owner_id=owner_id,
        entity_id=entity_id,
        kind=kind,
        actor=ACTOR,
    )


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
            if action == "created" and (payment.get("status") or "received") == "received":
                return _compose(
                    base, generated_from=f"payments/{record_id}",
                    date=payment.get("received_on"),
                    description=f"Payment {payment.get('reference') or record_id} "
                                f"for {invoice.get('number') or payment.get('invoice_id')}",
                    debit_account=cash, credit_account=counter,
                    amount_cents=amount, owner_id=payment.get("owner_id"),
                    entity_id=entity,
                )
            if action == "updated" and payment.get("status") == "bounced":
                if object_finance.find_journal_by_provenance(base, f"payments/{record_id}") is None:
                    return {"ok": True, "skipped": "no original entry to reverse"}
                return _compose(
                    base, generated_from=f"payments/{record_id}:bounced",
                    date=payment.get("received_on"),
                    description=f"Bounce reversal of payment {record_id}",
                    debit_account=counter, credit_account=cash,
                    amount_cents=amount, owner_id=payment.get("owner_id"),
                    entity_id=entity, kind="reversing",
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
            return _compose(
                base, generated_from=f"refunds/{record_id}",
                date=refund.get("refunded_on"),
                description=f"Refund on payment {refund.get('payment_id')}",
                debit_account=counter, credit_account=cash,
                amount_cents=int(refund.get("amount_cents") or 0),
                owner_id=refund.get("owner_id"),
                entity_id=invoice.get("entity_id", ""),
            )

        if collection == "invoices":
            if basis != "accrual":
                return {"ok": True, "skipped": "cash basis: no issue entry"}
            invoice = _get(base, "invoices", record_id)
            if invoice is None or invoice.get("status") != "sent":
                return {"ok": True, "skipped": "not an issued invoice"}
            if not receivable or not revenue:
                return {"ok": True, "skipped": "accounts unconfigured"}
            return _compose(
                base, generated_from=f"invoices/{record_id}:issued",
                date=invoice.get("issue_date"),
                description=f"Invoice {invoice.get('number') or record_id} issued",
                debit_account=receivable, credit_account=revenue,
                amount_cents=int(invoice.get("total_cents") or 0),
                owner_id=invoice.get("owner_id"),
                entity_id=invoice.get("entity_id", ""),
            )
    except Exception as exc:  # never break the dispatcher
        return {"ok": False, "error": str(exc)[:200]}
    return {"ok": True, "skipped": "unhandled event"}
