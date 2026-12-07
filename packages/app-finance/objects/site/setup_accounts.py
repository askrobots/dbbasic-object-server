"""setup_accounts -- 65 multi-entity, slice 4: seed an entity's chart of
accounts from its mode.

POST /finance/setup-accounts {entity_id}. A faithful port of the predecessor's
Entity.create_default_accounts / the setup_finance_accounts MCP tool: given one
of the caller's entities, create its fin_accounts based on the entity's `mode`
(simple = income + expenses; standard = a 15-account chart; double_entry = a
full 29-account chart). Idempotent -- an account already present for the entity
(matched by name, the predecessor's get_or_create key) is skipped, so running
it twice, or after adding a few accounts by hand, never duplicates.

Owner-gated in the handler (like app-timers' timer_actions): the entity must
belong to the caller, and every account is created owned by the caller and
scoped to that entity_id. No public/cross-owner path -- a caller can only set
up accounts for their own set of books.
"""

import json
import os

import object_access
import object_records

DATA_DIR_ENV = "DBBASIC_DATA_DIR"
ACCOUNTS_COLLECTION = "fin_accounts"
ENTITIES_COLLECTION = "entities"

# (account_type, name, code) per mode -- carried verbatim from the predecessor's
# Entity.STANDARD_ACCOUNTS / DOUBLE_ENTRY_ACCOUNTS (private source audit).
_SIMPLE = [
    ("income", "Income", "4000"),
    ("expense", "Expenses", "5000"),
]
_STANDARD = [
    ("asset", "Cash", "1010"), ("asset", "Checking Account", "1020"),
    ("asset", "Savings Account", "1030"), ("asset", "Accounts Receivable", "1100"),
    ("liability", "Accounts Payable", "2100"), ("income", "Income", "4000"),
    ("expense", "Cost of Goods Sold", "5000"), ("expense", "Rent", "5100"),
    ("expense", "Utilities", "5200"), ("expense", "Software & Subscriptions", "5300"),
    ("expense", "Marketing", "5400"), ("expense", "Travel", "5500"),
    ("expense", "Meals & Entertainment", "5600"), ("expense", "Payroll", "5700"),
    ("expense", "Taxes", "5800"),
]
_DOUBLE_ENTRY = [
    ("asset", "Cash", "1010"), ("asset", "Checking Account", "1020"),
    ("asset", "Savings Account", "1030"), ("asset", "Accounts Receivable", "1100"),
    ("asset", "Inventory", "1200"), ("asset", "Equipment", "1500"),
    ("asset", "Prepaid Expenses", "1510"), ("asset", "Barter Clearing", "1290"),
    ("liability", "Accounts Payable", "2100"),
    ("liability", "Credit Card", "2200"), ("liability", "Sales Tax Payable", "2300"),
    # Billed in advance, not yet earned (decision 4, 2026-11-30).
    ("liability", "Deferred Revenue", "2350"),
    ("liability", "Loans Payable", "2400"), ("equity", "Owner's Equity", "3100"),
    ("equity", "Retained Earnings", "3200"), ("equity", "Owner's Draw", "3300"),
    ("income", "Sales Revenue", "4100"), ("income", "Service Revenue", "4200"),
    ("income", "Other Income", "4900"), ("income", "Interest Income", "4910"),
    ("expense", "Cost of Goods Sold", "5000"),
    # Contra-COGS (decision 6, 2026-11-30): scrap proceeds and supplier
    # rebates bring the cost of what was sold down; expense-type accounts
    # that carry a credit balance, so the income statement nets them against
    # cost of goods instead of calling them income.
    ("expense", "Scrap Sales (contra-COGS)", "5010"),
    ("expense", "Vendor Rebates (contra-COGS)", "5020"),
    ("expense", "Rent", "5100"), ("expense", "Utilities", "5200"),
    ("expense", "Software & Subscriptions", "5300"), ("expense", "Marketing", "5400"),
    ("expense", "Travel", "5500"), ("expense", "Meals & Entertainment", "5600"),
    ("expense", "Payroll", "5700"), ("expense", "Insurance", "5800"),
    ("expense", "Depreciation", "5810"), ("expense", "Interest Expense", "5820"),
    ("expense", "Taxes", "5830"), ("expense", "Bank Fees", "5840"),
]
# The settings an account answers (decision 7, 2026-11-30): with a chart
# that has the account, setup maps the key to it -- only where the key is
# not set already, because an operator's own mapping is never overwritten.
# The banking pair is what /books-status reported as "Books NOT READY" on a
# fresh double-entry chart (reconcile.journal.interest_account had no
# account to point at at all, since the chart had no Interest Income).
SETTINGS_BY_ACCOUNT = (
    ("reconcile.journal.interest_account", "Interest Income"),
    ("reconcile.journal.fees_account", "Bank Fees"),
    ("payments.journal.tax_account", "Sales Tax Payable"),
    ("payments.journal.deferred_revenue_account", "Deferred Revenue"),
    ("barter.journal.clearing_account", "Barter Clearing"),
    ("inventory.journal.scrap_sales_account", "Scrap Sales (contra-COGS)"),
    ("inventory.journal.vendor_rebates_account", "Vendor Rebates (contra-COGS)"),
)

CHART_BY_MODE = {"simple": _SIMPLE, "standard": _STANDARD, "double_entry": _DOUBLE_ENTRY}


def _data_dir():
    return os.environ.get(DATA_DIR_ENV, object_records.DEFAULT_DATA_DIR)


def _error(status, message):
    return {"content_type": "application/json", "status": status,
            "body": json.dumps({"status": "error", "error": message})}


def POST(request):
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id")
    if not user_id:
        return _error(401, "Sign in to set up accounts.")

    entity_id = str(request.get("entity_id") or "").strip()
    if not entity_id:
        return _error(400, "entity_id is required.")

    base_dir = _data_dir()
    access = object_access.Access(identity, base_dir=base_dir)
    try:
        # access: the entity must be the caller's own: owner_id == user_id is checked on the next lines
        entity = object_records.get_collection_record(ENTITIES_COLLECTION, entity_id, base_dir=base_dir)
    except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError):
        return _error(404, f"Entity not found: {entity_id}")
    if entity.get("owner_id") != user_id:
        return _error(403, "That entity belongs to another owner.")
    # Owning the entity narrows the permission engine, never replaces it.
    if not access.can("update", ENTITIES_COLLECTION, entity):
        return _error(403, "No permission rule lets you change this entity.")
    # Owning a row is stricter than the allow rules, not than a require.
    if not access.within_requires("read", ENTITIES_COLLECTION, entity):
        return _error(404, f"Entity not found: {entity_id}")

    mode = (entity.get("mode") or "simple").strip()
    chart = CHART_BY_MODE.get(mode)
    if chart is None:
        return _error(400, f"Unknown entity mode: {mode!r}")

    # Idempotent: match the predecessor's get_or_create-by-name. Only this
    # entity's existing accounts count -- two entities may share account names.
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        all_accounts = object_records.read_collection_records(ACCOUNTS_COLLECTION, base_dir=base_dir)
    except (LookupError, OSError, ValueError):
        all_accounts = []
    mine = [a for a in all_accounts if a.get("entity_id") == entity_id]
    try:
        access.refuse_if_fenced(ACCOUNTS_COLLECTION, mine)
    except object_access.EvidenceFencedError:
        # Some of this entity's accounts are outside a fence the caller is
        # held to: matching names against only the rest would add duplicates.
        return _error(403, "A required condition keeps you from some of this entity's accounts; "
                           "nothing was set up.")
    have = {a.get("name") for a in all_accounts if a.get("entity_id") == entity_id}

    created, skipped = 0, 0
    ids = {a.get("name"): a.get("id") for a in all_accounts if a.get("entity_id") == entity_id}
    for account_type, name, code in chart:
        if name in have:
            skipped += 1
            continue
        # access: accounts of the caller's own entity, after the owner check above
        row = object_records.create_collection_record(
            ACCOUNTS_COLLECTION,
            {"name": name, "code": code, "account_type": account_type,
             "entity_id": entity_id, "owner_id": user_id, "is_active": "true"},
            base_dir=base_dir, actor="setup_accounts",
            row_check=access.row_check("create", ACCOUNTS_COLLECTION),
        )
        ids[name] = row["id"]
        created += 1
    mapped = _map_settings(base_dir, ids, access=access)

    _logger.info("setup_accounts", entity_id=entity_id, mode=mode, created=created, skipped=skipped)
    return {"content_type": "application/json",
            "body": json.dumps({"status": "ok", "mode": mode,
                                "created": created, "skipped": skipped,
                                "settings": mapped})}


def _map_settings(base_dir, ids, *, access):
    """Point each unset setting at the account that answers it, when this
    chart has one. Returns {key: account_id} for what was written. A box
    without app-settings is left alone: the keys are then the operator's."""
    try:
        # access: box configuration, read to leave an operator's own mapping alone
        settings = object_records.read_collection_records("app_settings", base_dir=base_dir)
    except Exception:
        return {}
    have = {row.get("key") for row in settings if str(row.get("value") or "").strip()}
    mapped = {}
    for key, account_name in SETTINGS_BY_ACCOUNT:
        account_id = ids.get(account_name)
        if key in have or not account_id:
            continue
        existing = next((row for row in settings if row.get("key") == key), None)
        if existing is not None:
            # access: box configuration, an unset key written by the account setup the entity's owner asked for
            object_records.update_collection_record(
                "app_settings", existing["id"], {"value": account_id},
                base_dir=base_dir, actor="setup_accounts", row_check=access.row_check("update", "app_settings"))
        else:
            # access: box configuration, an unset key written by the account setup the entity's owner asked for
            object_records.create_collection_record(
                "app_settings", {"key": key, "value": account_id},
                base_dir=base_dir, actor="setup_accounts", row_check=access.row_check("create", "app_settings"))
        mapped[key] = account_id
    return mapped
