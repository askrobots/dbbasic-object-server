"""Structural tests for packages/app-finance (double-entry accounting v1).

Mirrors the package/schema/permission testing conventions used for
packages/app-invoices in tests/test_app_invoices_package.py. Behavior
tests for the computed helpers (journal_totals/trial_balance) live in
tests/test_object_finance.py -- there is no HANDLES totals handler in
this package to test here (deliberate; see object_finance.py's module
docstring and dbbasic-package.json's description).
"""

import json
import re
from pathlib import Path

import object_packages
import object_permissions
import object_schemas
from package_pins import assert_includes_in_order

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"
APP_FINANCE_DIR = PACKAGES_ROOT / "app-finance"

# Field types that store money as a float/decimal rather than integer cents
# -- the doctrine this package must never violate (00-doctrine-and-contract.md).
_FLOAT_MONEY_TYPES = {"float", "number", "currency"}

# 0.4.0 added `denominations`: what a unit of value is and how finely it
# divides (object_money.py). Amounts are integers of the smallest unit, so
# this is the collection that says where the decimal point goes.
_SCHEMA_NAMES = ("denominations", "rates", "fin_accounts", "fin_journals",
                 "fin_journal_lines", "fin_recurring",
                 # 0.7.0: settled books stay settled -- the closed-period
                 # gate the predecessor modeled and this system lacked.
                 "fin_closed_periods",
                 # 0.9.0: the materials half of time and materials. An
                 # expense is an accounting fact first and a billable item
                 # second, which is why it lives with the books.
                 "expenses")

# Collections that are shared REFERENCE data rather than per-owner business
# records: a denomination is the same fact in every set of books (gold is
# gold), so unlike the rest of finance it carries no entity_id scoping FK
# and it ships seeded rows instead of a bare header. `rates` is shared in the
# same way (an observed price is not owned by one set of books) but ships
# header-only, since rates are fetched rather than seeded.
_REFERENCE_COLLECTIONS = ("denominations", "rates")
_SEEDED_REFERENCE = ("denominations",)


def _schema(name):
    return json.loads((APP_FINANCE_DIR / "schemas" / f"{name}.json").read_text())


def test_get_package_normalizes_app_finance_manifest():
    package = object_packages.get_package("app-finance", root=PACKAGES_ROOT)

    assert package["id"] == "app-finance"
    assert package["name"] == "Finance"
    assert {schema["collection"] for schema in package["schemas"]} >= set(_SCHEMA_NAMES)
    # site_setup_accounts (65 slice 4) added the Setup Accounts action object.
    # site_journal_view was retrofitted away (stage-6): the journal detail
    # page is now a seeded 59 view (site_view_render), not a bespoke object.
    # hook_fin_journals: the balance-enforcement pre-write hook (internal --
    # no public execute rule; the write path runs it, never HTTP).
    # 0.7.0 deletes the bespoke /accounts and /journals list page objects
    # too: both held no business logic and are now seeded VIEW records over
    # the generic `list` block.
    assert {obj["id"] for obj in package["objects"]} >= {
        "site_trial_balance",
        "site_setup_accounts", "hook_fin_journals",
        # 0.7.0: the line-side closed-period gate -- a journal's amounts
        # live in its lines, so freezing the journal alone froze nothing.
        "hook_fin_journal_lines",
        "action_reverse_journal", "system_fin_recurring_runner",
        # 0.6.0: the P&L + balance sheet page, the two statements this
        # package listed as deferred from v1 (object_finance.py's docstring).
        "site_statements",
        # 0.9.0: expenses -- the approval gate and the journal it composes.
        "hook_expenses", "system_expense_books",
        # 0.10.0 shipped system_expense_attention for expenses at
        # `submitted`; 0.17.0 declares that count in the manifest instead.
    }
    assert {"path": "permissions/rules.json"} in package["permissions"]
    # + a site_routes seed for /finance/setup-accounts and /journals/{id},
    # + a views seed for the retrofitted journal detail view.
    assert {entry["collection"] for entry in package["seed"]} >= set(_SCHEMA_NAMES) | {"views", "site_routes"}


def test_dry_run_app_finance_package_is_safe(tmp_path):
    object_root = tmp_path / "objects"
    object_root.mkdir()

    plan = object_packages.dry_run_package(
        "app-finance",
        root=PACKAGES_ROOT,
        base_dir=tmp_path / "data",
        object_roots=[object_root],
    )

    assert plan["safe_to_install"] is True
    assert plan["warnings"] == []
    assert {schema["collection"] for schema in plan["schemas"]} >= set(_SCHEMA_NAMES)


def test_install_app_finance_package_loads_schemas(tmp_path):
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()

    object_packages.install_package(
        "app-finance", root=PACKAGES_ROOT, base_dir=data_dir, object_roots=[object_root],
    )

    for name in _SCHEMA_NAMES:
        schema = object_schemas.get_schema(name, base_dir=data_dir)
        assert schema["name"] == name

    assert (object_root / "site" / "trial_balance.py").is_file()
    # journal_view.py was deleted (stage-6 retrofit): the journal detail
    # page is now a seeded 59 view, not an installed object file.
    assert not (object_root / "site" / "journal_view.py").exists()
    # accounts.py/journals.py were deleted (0.7.0): the /accounts and
    # /journals list pages are now seeded VIEW records too.
    assert not (object_root / "site" / "accounts.py").exists()
    assert not (object_root / "site" / "journals.py").exists()


def test_schema_json_files_are_valid_and_versioned():
    # Every finance collection gained an entity_id scoping FK (65 multi-entity)
    # -- an additive relation field -- so each version bumped by one from its
    # prior value: fin_accounts 2->3, fin_journals 2->3, the rest 1->2.
    for name in _SCHEMA_NAMES:
        payload = _schema(name)
        assert payload["name"] == name
        if name in _REFERENCE_COLLECTIONS:
            continue
        # entity_id is present on every finance collection, a relation into
        # the entities collection (scoping FK, not composition).
        by_name = {f["name"]: f for f in payload["fields"]}
        assert by_name["entity_id"]["relation"]["collection"] == "entities", name
        if name == "fin_accounts":
            # hierarchy tree view (60) + generated_from (61) history, now + entity_id
            assert payload["version"] >= 3
            assert payload["views"]["list_mode"] == "tree"
        elif name == "fin_journals":
            # generated_from (61) + entity_id (65) + hooks.before_write (v4)
            # + totals rollups (v5) + kind standard|adjusting|reversing|closing
            # (v6, the books spine) + capabilities.comments/attachments
            # (v7 -- "what is this journal FOR" is the commonest question a
            # set of books has to answer, and the supporting document and
            # the reasoning both attach WITHOUT mutating the posted entry)
            # + unique generated_from (v8 -- one journal per provenance
            # marker; tests/test_finance_action_claims.py)
            # + locked_when on posted (v9 -- posted is final for every
            # writer; until then nothing froze a posted journal at all)
            # + the unique message reworded for the person refused (v10)
            assert payload["version"] >= 10
            assert [rule["when"] for rule in payload["locked_when"]] == [{"status": ["posted"]}]
            assert_includes_in_order(payload["views"]["filter_fields"], ["status", "kind"])
            assert payload["hooks"] == {"before_write": "hook_fin_journals"}
            assert payload["views"]["list_mode"] == "table"
        else:
            # fin_journal_lines: 2 -> 3 (hooks.before_write, closed periods);
            # fin_recurring stays at 2 (entity_id).
            if payload["name"] == "fin_journal_lines":
                assert payload["version"] >= 3
                assert payload["hooks"] == {"before_write": "hook_fin_journal_lines"}
            elif payload["name"] == "expenses":
                # 1 -> 2: generated_from, unique, so one scan books one
                # expense (confirm_scan retries and double clicks)
                # 2 -> 3: locked_when on approved/billed and validation.min 1
                # on amount_cents, which replaced the hook's copies of both
                assert payload["version"] >= 3
                # 4 -> 5 (0.19.0): one receipt substantiates one expense.
                assert payload["unique"] == [
                    {"fields": ["generated_from"],
                     "message": "That scan has already been confirmed into an expense."},
                    {"fields": ["receipt_scan_id"],
                     "message": "That receipt already substantiates another expense. "
                                "One receipt, one claim."}]
            elif payload["name"] == "fin_closed_periods":
                assert payload["version"] >= 1   # new in 0.7.0
            else:
                assert payload["version"] >= 2
            assert payload["views"]["list_mode"] == "table"


def test_no_money_field_uses_a_float_or_currency_type():
    for name in _SCHEMA_NAMES:
        for field in _schema(name)["fields"]:
            field_name = field["name"]
            field_type = field.get("type")
            if "_cents" in field_name:
                # A derived money field (rollup sum of integer-cents inputs)
                # is `computed`; every stored/writable money field stays
                # integer. Both keep money out of float-shaped types.
                assert field_type in ("integer", "computed"), (
                    f"{name}.{field_name} must be integer (or computed over "
                    f"integers), got {field_type!r}"
                )
                if field_type == "computed":
                    rollup = field.get("rollup") or {}
                    assert rollup.get("field", "").endswith("_cents"), (
                        f"{name}.{field_name} computed money must derive from "
                        f"a _cents field"
                    )
            assert field_type not in _FLOAT_MONEY_TYPES, (
                f"{name}.{field_name} uses a float-shaped type {field_type!r}"
            )


def test_fin_accounts_has_the_five_real_account_types():
    by_name = {f["name"]: f for f in _schema("fin_accounts")["fields"]}
    account_type = by_name["account_type"]
    assert account_type["type"] == "enum"
    assert_includes_in_order(account_type["enum"], ["asset", "liability", "equity", "income", "expense"])
    assert account_type["required"] is True


def test_fin_accounts_parent_id_is_a_self_relation():
    by_name = {f["name"]: f for f in _schema("fin_accounts")["fields"]}
    parent = by_name["parent_id"]
    assert parent["relation"]["collection"] == "fin_accounts"
    assert "required" not in parent or not parent["required"]


def test_fin_accounts_search_fields_match_the_brief():
    schema = _schema("fin_accounts")
    assert_includes_in_order(schema["search"]["fields"], ["name", "code"])


def test_fin_journals_status_transition_is_draft_to_posted_owner_gated_only():
    """No balance check anywhere in this guard -- posting is a bare status
    flip, matching the source's own gap exactly (see dbbasic-package.json).
    """
    by_name = {f["name"]: f for f in _schema("fin_journals")["fields"]}
    status = by_name["status"]
    assert status["type"] == "enum"
    assert_includes_in_order(status["enum"], ["draft", "posted"])
    assert status["default"] == "draft"

    transitions = status["transitions"]
    assert transitions == {
        "draft": [{"to": "posted", "when": {"owner_id": "$user_id"}}],
    }
    # posted is terminal: no entry in the transitions map at all.
    assert "posted" not in transitions


def test_fin_journals_status_help_documents_no_balance_enforcement():
    by_name = {f["name"]: f for f in _schema("fin_journals")["fields"]}
    help_text = by_name["status"]["help"].lower()
    assert "not enforced" in help_text or "does not check" in help_text or "does not enforce" in help_text \
        or "does not" in help_text


def test_fin_journal_lines_uses_append_storage():
    schema = _schema("fin_journal_lines")
    assert schema["storage"] == "append"


def test_fin_journal_lines_debit_and_credit_are_integer_cents():
    by_name = {f["name"]: f for f in _schema("fin_journal_lines")["fields"]}
    for name in ("debit_cents", "credit_cents"):
        assert by_name[name]["type"] == "integer"
        assert by_name[name]["default"] == "0"


def test_fin_journal_lines_has_no_search_config():
    schema = _schema("fin_journal_lines")
    assert "search" not in schema


def test_fin_journal_lines_relations_point_at_journals_and_accounts():
    by_name = {f["name"]: f for f in _schema("fin_journal_lines")["fields"]}
    assert by_name["journal_id"]["relation"]["collection"] == "fin_journals"
    assert by_name["journal_id"]["required"] is True
    assert by_name["account_id"]["relation"]["collection"] == "fin_accounts"
    assert by_name["account_id"]["required"] is True


def test_fin_recurring_fields_match_the_brief():
    schema = _schema("fin_recurring")
    by_name = {f["name"]: f for f in schema["fields"]}
    assert_includes_in_order(by_name["frequency"]["enum"], ["daily", "weekly", "monthly", "quarterly", "yearly"])
    assert by_name["frequency"]["default"] == "monthly"
    assert by_name["auto_post"]["type"] == "boolean"
    assert by_name["auto_post"]["default"] == "false"
    assert by_name["is_active"]["type"] == "boolean"
    assert by_name["is_active"]["default"] == "true"
    assert by_name["template_lines"]["type"] == "textarea"
    assert "next_run" in by_name
    assert "last_run" in by_name


def test_every_schema_has_created_at_read_only_and_owner_id():
    for name in _SCHEMA_NAMES:
        by_name = {f["name"]: f for f in _schema(name)["fields"]}
        assert by_name["created_at"]["read_only"] is True
        assert by_name["owner_id"]["type"] == "text"


def test_seed_tsvs_have_no_data_rows_and_match_schema_field_order():
    """Header-only seeds, matching the established precedent (app-invoices,
    app-orders, app-catalog, app-tasks, app-notes, app-contacts all ship
    header-only seeds).
    """
    for name in _SCHEMA_NAMES:
        schema = _schema(name)
        path = APP_FINANCE_DIR / "seed" / f"{name}.tsv"
        lines = path.read_text().splitlines()
        if name in _SEEDED_REFERENCE:
            # Reference data, not user data: an install that did not know
            # USD divides into two places and BTC into eight could not render
            # an amount at all, so these rows ship. Still schema-ordered, and
            # every row is_system so operator-defined units stay separable.
            assert len(lines) > 1, f"{name}.tsv is reference data and should ship rows"
            assert all(row.split("\t")[6] == "true" for row in lines[1:])
        else:
            assert len(lines) == 1, f"{name}.tsv should be header-only"
        header = lines[0].split("\t")
        assert header == [f["name"] for f in schema["fields"]]


def _app_finance_policy():
    payload = json.loads((APP_FINANCE_DIR / "permissions" / "rules.json").read_text())
    return object_permissions.policy_from_dict({"access_mode": "role_based", "rules": payload["rules"]})


def test_the_bookkeeper_and_the_owner_keep_the_books_and_a_customer_does_not():
    """Decision 5 (owner, 2026-11-30): the chart of accounts and the
    journals are the business's books, kept by role:finance (the bookkeeper)
    and role:owner. They used to be every signed-in user's own rows -- a
    customer could keep a chart, post journals, and read the journals the
    books composed for their own payments."""
    policy = _app_finance_policy()
    customer = object_permissions.PermissionSubject(user_id="7")
    for collection in ("fin_accounts", "fin_journals", "fin_journal_lines", "fin_recurring",
                       "fin_closed_periods"):
        for action in (object_permissions.CREATE, object_permissions.READ):
            decision = object_permissions.check_permission(
                customer, action, policy=policy, collection=collection,
                record={"owner_id": "7"} if action != object_permissions.CREATE else None)
            assert decision.allowed is False, f"{collection}/{action} for a customer"
    for role in ("finance", "owner"):
        subject = object_permissions.PermissionSubject(user_id="7", roles=(role,))
        _keeper_can_crud(policy, subject)


def _keeper_can_crud(policy, subject):
    records = {
        "fin_accounts": {"owner_id": "7", "name": "Cash", "account_type": "asset"},
        "fin_journals": {"owner_id": "7", "date": "2026-07-01", "status": "draft"},
        "fin_journal_lines": {"owner_id": "7", "journal_id": "j_1", "account_id": "a_1"},
        "fin_recurring": {"owner_id": "7", "name": "Rent"},
    }
    for collection, record in records.items():
        for action in (
            object_permissions.CREATE, object_permissions.READ,
            object_permissions.UPDATE, object_permissions.DELETE,
        ):
            decision = object_permissions.check_permission(
                subject, action, policy=policy, collection=collection, record=record,
            )
            assert decision.allowed is True, f"{collection}/{action} should be allowed for {subject.roles}"


def test_others_cannot_touch_someone_elses_records():
    policy = _app_finance_policy()
    subject = object_permissions.PermissionSubject(user_id="8")
    records = {
        "fin_accounts": {"owner_id": "7", "name": "Cash", "account_type": "asset"},
        "fin_journals": {"owner_id": "7", "date": "2026-07-01", "status": "draft"},
        "fin_journal_lines": {"owner_id": "7", "journal_id": "j_1", "account_id": "a_1"},
        "fin_recurring": {"owner_id": "7", "name": "Rent"},
    }
    for collection, record in records.items():
        for action in (
            object_permissions.READ, object_permissions.UPDATE, object_permissions.DELETE,
        ):
            decision = object_permissions.check_permission(
                subject, action, policy=policy, collection=collection, record=record,
            )
            assert decision.allowed is False, f"{collection}/{action} should be denied for a non-owner"


def test_anonymous_cannot_read_any_collection():
    policy = _app_finance_policy()
    records = {
        "fin_accounts": {"owner_id": "7", "name": "Cash", "account_type": "asset"},
        "fin_journals": {"owner_id": "7", "date": "2026-07-01", "status": "draft"},
        "fin_journal_lines": {"owner_id": "7", "journal_id": "j_1", "account_id": "a_1"},
        "fin_recurring": {"owner_id": "7", "name": "Rent"},
    }
    for collection, record in records.items():
        decision = object_permissions.check_permission(
            None, object_permissions.READ, policy=policy, collection=collection, record=record,
        )
        assert decision.allowed is False


def test_site_pages_are_publicly_executable():
    """Public execute on the *page objects* (they show a sign-in prompt to
    visitors), never public read on a collection -- same split app-invoices
    and app-catalog use. Only on page objects this package SHIPS:
    site_accounts and site_journals are seeded views now, and a grant for an
    id nothing ships makes whatever is later created under that id public
    (bug-reports/2026-11-28-06-14-43).
    """
    # site_journal_view is gone (stage-6 retrofit): the journal detail page
    # is now site_view_render, granted public execute by app-views itself,
    # not by a per-package rule here (see packages/app-views/permissions).
    policy = _app_finance_policy()
    for object_id, expected in (("site_trial_balance", True),
                                ("site_accounts", False), ("site_journals", False)):
        decision = object_permissions.check_permission(
            None, object_permissions.EXECUTE, policy=policy, object_id=object_id,
        )
        assert decision.allowed is expected, object_id


def test_no_disallowed_org_names_leak_into_the_package():
    """Public repo hygiene: no internal org/codename references anywhere
    in this package's source.
    """
    # Built from fragments so this guard file itself stays clean of the very
    # internal names it forbids (otherwise the test would flag its own source).
    banned = re.compile(
        "|".join([r"\b" + "q" + "9" + r"\b", "ask" + "robots", r"\b" + "wo" + "ld" + r"\b"]),
        re.IGNORECASE,
    )
    for path in APP_FINANCE_DIR.rglob("*"):
        if "__pycache__" in path.parts:
            continue  # compiled bytes can match a name by chance
        if path.is_dir():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert not banned.search(text), f"disallowed reference found in {path}"


def test_object_finance_module_has_no_disallowed_org_names():
    """object_finance.py lives at the repo root, not inside packages/
    app-finance/ (see dbbasic-package.json's description), so the repo-
    hygiene sweep above never walks it -- covered here explicitly instead.
    """
    banned = re.compile(
        "|".join([r"\b" + "q" + "9" + r"\b", "ask" + "robots", r"\b" + "wo" + "ld" + r"\b"]),
        re.IGNORECASE,
    )
    path = Path(__file__).resolve().parents[1] / "object_finance.py"
    text = path.read_text(encoding="utf-8", errors="ignore")
    assert not banned.search(text), f"disallowed reference found in {path}"


# --- 0.11.0: the expenses index the attention count had been assuming --------
#
# 0.10.0 shipped a provider counting expenses at `submitted` and pointed it
# at /expenses?status=submitted. `expenses` had a schema, a hook, a books
# poster and a badge on the home page, and no route on the box served
# /expenses -- so the queue was a number on a poster. Same fix as /accounts
# and /journals got in 0.7.0: a views record, a route, a door.


def _finance_seed_rows(name):
    import csv

    with open(APP_FINANCE_DIR / "seed" / f"{name}.tsv", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def test_the_expenses_index_is_a_seeded_view_over_the_list_block():
    rows = [row for row in _finance_seed_rows("views") if row["id"] == "view_expenses"]
    assert len(rows) == 1
    view = rows[0]
    assert view["route"] == "/expenses"
    blocks = json.loads(view["blocks"])
    assert len(blocks) == 1
    block = blocks[0]
    assert block["kind"] == "list"
    assert block["collection"] == "expenses"
    assert block["add"] is True          # claiming an expense is form work
    assert block["link"] is False        # /expenses/{id} is not seeded here


def test_the_expenses_route_points_at_the_generic_renderer():
    rows = [row for row in _finance_seed_rows("site_routes")
            if row["id"] == "route_expenses_index"]
    assert len(rows) == 1
    assert rows[0]["pattern"] == "/expenses"
    assert rows[0]["object_id"] == "site_view_render"


def test_expenses_gets_a_money_door_beside_the_ledger_pages():
    package = object_packages.get_package("app-finance", root=PACKAGES_ROOT)
    entry = next(row for row in package["nav"] if row["id"] == "expenses")

    assert entry["path"] == "/expenses"
    assert entry["group"] == "Money"
    assert entry["surface"] == "member"


def test_the_expenses_count_opens_the_index_and_claims_no_filter():
    """The status filter comes from the schema's own filter_fields, drawn
    as a bar on the page. Nothing reads it out of the URL, so the path
    that ships is the honest index rather than a link that would land on
    every expense while the badge beside it said four."""
    package = object_packages.get_package("app-finance", root=PACKAGES_ROOT)
    source = next(row for row in package["attention"]
                  if row["id"] == "expenses_to_approve")

    assert source["path"] == "/expenses"
    assert "?" not in source["path"]
    assert source["nav_id"] == "expenses"
    assert "status" in _schema("expenses")["views"]["filter_fields"]
