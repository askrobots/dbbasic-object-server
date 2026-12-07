"""A package can switch the owner fallback off for a collection.

The engine's last resort (docs/permissions-model.md, the decision flowchart)
is the owner fallback: with no rule matching, whoever a record's `owner_id`,
`user_id` or `created_by` names may read, update and delete it. That is the
documented default and it is not changed here.

What it meant for a package that deliberately grants only READ on a
collection -- template_runs ("READ ONLY, and the absence of update is the
enforcement of the state machine"), wallet_entries ("No create/update/
delete") -- is that the absence enforced nothing in the engine: asked about
the owner's own row, `check_permission` said yes.

Where that answer reaches, as measured by the tests below:

- NOT the generic record API on a stock install. PUT and DELETE first ask the
  collection-level question with no record (so a missing id cannot be told
  from a forbidden one), the fallback needs a record, and with no update or
  delete rule on the collection that first question is a 403. So the
  reported "a run's owner can PUT their own run" does not reproduce there.
- The record API as soon as ANY allow rule for that action lets the subject
  through the first question -- a role rule with a row filter is enough. The
  record-level check then falls through to the owner fallback for a row the
  filter does not cover.
- Every in-object check, `object_access.Access.can("update", ...)`, which has
  no first question at all.

The opt-out is a rule, so it installs, upgrades and retires like any other:

    {"effect": "deny", "principal": "owner_fallback",
     "actions": ["update", "delete"], "collection": "template_runs"}

It removes the fallback and nothing else. An explicit allow rule still
grants (it is consulted first), admins are decided before any rule, and
in-process writers never ask.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import object_access
import object_identity
import object_packages
import object_permission_store
import object_permissions as permissions
import object_records
import object_server

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"

OWNER = permissions.PermissionSubject(user_id="7")
STRANGER = permissions.PermissionSubject(user_id="8")
ADMIN = permissions.PermissionSubject(user_id="1", roles=("admin",))
MINE = {"id": "r1", "owner_id": "7", "status": "succeeded"}


def opt_out(actions=("update", "delete"), **where):
    return permissions.PermissionRule.deny(
        permissions.OWNER_FALLBACK, actions, reason="runs are immutable to their owner", **where)


def policy(*rules):
    return permissions.PermissionPolicy(access_mode="role_based", rules=tuple(rules))


READ_OWN = permissions.PermissionRule.allow(
    "registered", ["read"], collection="runs", row_filter={"owner_id": "$user_id"},
    reason="a person reads their own runs")


def ask(subject, action, active, record=MINE, collection="runs", **kwargs):
    return permissions.check_permission(
        subject, action, policy=active, collection=collection, record=record, **kwargs)


# =============================================================================
# The engine
# =============================================================================

@pytest.mark.parametrize("action", ["update", "delete"])
def test_the_default_is_unchanged_an_owner_may_change_their_own_row_with_no_rule(action):
    """The documented fallback, pinned so the opt-out below is seen to be
    the only thing that takes it away."""
    decision = ask(OWNER, action, policy(READ_OWN))
    assert decision.allowed and decision.reason == "record owner"
    assert not ask(STRANGER, action, policy(READ_OWN)).allowed


@pytest.mark.parametrize("action", ["update", "delete"])
def test_an_opt_out_refuses_the_owner_what_no_rule_grants(action):
    decision = ask(OWNER, action, policy(READ_OWN, opt_out(collection="runs")))
    assert not decision.allowed
    assert (decision.code, decision.http_status) == ("forbidden", 403)
    assert decision.reason == "runs are immutable to their owner"


def test_an_opt_out_names_its_actions_and_leaves_the_rest_of_the_fallback():
    active = policy(opt_out(collection="runs"))            # no read rule at all
    assert ask(OWNER, "read", active).reason == "record owner"
    assert not ask(OWNER, "update", active).allowed
    everything = policy(opt_out(actions=("*",), collection="runs"))
    assert not ask(OWNER, "read", everything).allowed


def test_an_explicit_grant_still_grants_what_the_opt_out_withholds():
    """The difference from an ordinary deny, and the reason this is its own
    thing: a deny would beat the grant. Packages that grant an owner update
    on purpose keep working whatever opt-outs sit beside the grant."""
    write_own = permissions.PermissionRule.allow(
        "registered", ["update"], collection="runs",
        row_filter={"owner_id": "$user_id", "status": "draft"}, reason="drafts are editable")
    active = policy(READ_OWN, write_own, opt_out(collection="runs"))
    draft = {**MINE, "status": "draft"}
    assert ask(OWNER, "update", active, record=draft).reason == "drafts are editable"
    assert not ask(OWNER, "update", active).allowed          # settled: the filter says no
    # ...and without the opt-out the fallback made that filter decorative.
    assert ask(OWNER, "update", policy(READ_OWN, write_own)).reason == "record owner"


def test_an_opt_out_is_not_a_deny_for_anybody_else():
    support = permissions.PermissionRule.allow(
        "role:support", ["update"], collection="runs", reason="support repairs runs")
    active = policy(support, opt_out(collection="runs"))
    helper = permissions.PermissionSubject(user_id="9", roles=("support",))
    owner_in_support = permissions.PermissionSubject(user_id="7", roles=("support",))
    assert ask(helper, "update", active).reason == "support repairs runs"
    assert ask(owner_in_support, "update", active).reason == "support repairs runs"


def test_an_admin_is_decided_before_the_opt_out():
    for action in ("read", "update", "delete"):
        assert ask(ADMIN, action, policy(opt_out(actions=("*",), collection="runs"))).allowed


def test_an_opt_out_covers_only_the_resource_it_names():
    active = policy(opt_out(collection="runs"))
    assert ask(OWNER, "update", active, collection="notes").reason == "record owner"
    everywhere = policy(opt_out())                           # no collection: the whole policy
    assert not ask(OWNER, "update", everywhere, collection="notes").allowed


@pytest.mark.parametrize("key", permissions.OWNER_KEYS)
def test_an_opt_out_covers_every_owner_key(key):
    """A grant row names its grantee in `user_id`; that makes the grantee an
    owner as far as the fallback is concerned."""
    row = {"id": "g1", key: "7"}
    assert ask(OWNER, "update", policy(), record=row).reason == "record owner"
    assert not ask(OWNER, "update", policy(opt_out(collection="runs")), record=row).allowed


def test_an_opt_out_with_a_row_filter_covers_the_rows_it_names():
    settled = opt_out(collection="runs", row_filter={"status": "succeeded"})
    assert not ask(OWNER, "update", policy(settled)).allowed
    assert ask(OWNER, "update", policy(settled), record={**MINE, "status": "queued"}).allowed


def test_an_opt_out_outside_its_time_window_does_nothing():
    expired = opt_out(collection="runs", expires_at="2026-01-01T00:00:00Z")
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert ask(OWNER, "update", policy(expired), now=now).reason == "record owner"


def test_an_opt_out_covers_the_user_object_convention_too():
    """`u_7_report` belongs to user 7 with no rule; an opt-out naming the
    object is the "future stricter policy" the ownership docs anticipate."""
    def source(active):
        return permissions.check_permission(
            OWNER, "source", policy=active, object_id="u_7_report")
    assert source(policy()).reason == "object owner"
    assert not source(policy(opt_out(actions=("source",), object_id="u_7_report"))).allowed


def test_owner_fallback_is_not_a_principal_anyone_is():
    """As an allow it would grant nothing and look like it granted
    something, so it does not parse; as a deny it never matches a subject in
    the deny pass (it is not about a subject)."""
    with pytest.raises(ValueError, match="owner_fallback"):
        permissions.rule_from_dict({"effect": "allow", "principal": "owner_fallback",
                                    "actions": ["update"], "collection": "runs"})
    parsed = permissions.rule_from_dict({"effect": "deny", "principal": "owner_fallback",
                                         "actions": ["update"], "collection": "runs"})
    assert permissions.rule_from_dict(permissions.rule_to_dict(parsed)) == parsed
    write_all = permissions.PermissionRule.allow("registered", ["update"], collection="runs")
    assert ask(STRANGER, "update", policy(write_all, opt_out(collection="runs"))).allowed
    assert not permissions.principal_matches("owner_fallback", OWNER, policy(), record=MINE)


def test_the_row_filter_planner_still_offers_a_superset():
    """The planner is untouched: it still proposes the owner's rows, and the
    engine -- the only authority on a returned row -- refuses them."""
    active = policy(opt_out(actions=("read",), collection="runs"))
    plan = permissions.plan_row_filter(OWNER, "read", policy=active, collection="runs")
    assert not plan.all_rows and "owner_id" in plan.fields()
    assert not ask(OWNER, "read", active).allowed


# =============================================================================
# The shipped packages
# =============================================================================

def _shipped():
    rules, schemas = [], {}
    for manifest_path in sorted(PACKAGES_ROOT.glob("*/dbbasic-package.json")):
        manifest = json.loads(manifest_path.read_text())
        for entry in manifest.get("permissions", []):
            fragment = json.loads((manifest_path.parent / entry["path"]).read_text())
            rules += [(manifest["id"], rule) for rule in fragment["rules"]]
        for entry in manifest.get("schemas", []):
            schemas[entry["collection"]] = (
                manifest["id"], json.loads((manifest_path.parent / entry["path"]).read_text()))
    return rules, schemas


def _full_policy(rules):
    return permissions.PermissionPolicy(
        access_mode="role_based",
        rules=tuple(permissions.rule_from_dict({**rule, "package": package})
                    for package, rule in rules))


# Every collection whose package says, in its own rule or schema text, that
# the people it belongs to do not change (or do not remove) its rows.
OPTED_OUT = {
    "agent_registry": ("app-agents", {"update", "delete"}),
    "ai_usage": ("app-shell", {"update", "delete"}),
    "attention_counts": ("app-nav", {"update", "delete"}),
    "backorders": ("app-catalog", {"delete"}),
    "stock_moves": ("app-catalog", {"update", "delete"}),
    "payments": ("app-payments", {"update", "delete"}),
    "refunds": ("app-payments", {"update", "delete"}),
    "bank_lines": ("app-banking", {"delete"}),
    "bank_statement_imports": ("app-banking", {"update", "delete"}),
    "conversions": ("app-analytics", {"update", "delete"}),
    "disputes": ("app-disputes", {"delete"}),
    # Reason codes are cited by voids and corrections; whoever seeded one
    # must not rename or delete it out from under them (retire: active false).
    "correction_reasons": ("app-counter", {"update", "delete"}),
    # A manager's approval is given once; the approver does not edit it.
    "counter_approvals": ("app-counter", {"update", "delete"}),
    # Goodwill given and a remake's links are facts, not drafts.
    "goodwill": ("app-counter", {"update", "delete"}),
    "remakes": ("app-counter", {"update", "delete"}),
    "waste_logs": ("app-counter", {"update", "delete"}),
    "expense_categories": ("app-finance", {"update", "delete"}),
    "fringe_benefits": ("app-finance", {"read", "update", "delete"}),
    "mileage_logs": ("app-finance", {"delete"}),
    "mileage_rates": ("app-finance", {"update", "delete"}),
    "vehicles": ("app-finance", {"delete"}),
    # The books are the business's, kept by role:finance and role:owner
    # (decision 5, 2026-11-30); a composed journal's row owner is often the
    # customer whose payment it books.
    "fin_accounts": ("app-finance", {"read", "update", "delete"}),
    "fin_journals": ("app-finance", {"read", "update", "delete"}),
    "fin_journal_lines": ("app-finance", {"read", "update", "delete"}),
    "fin_recurring": ("app-finance", {"read", "update", "delete"}),
    "fin_closed_periods": ("app-finance", {"read", "update", "delete"}),
    "loss_events": ("app-assets", {"delete"}),
    "invoice_lines": ("app-invoices", {"delete"}),
    "invoices": ("app-invoices", {"delete"}),
    # Applying a credit moves money on an invoice: staff's, not its owner's.
    "invoice_credits": ("app-invoices", {"update", "delete"}),
    # A payment the supplier has been told about (remitted) is a fact both
    # companies hold; the grant to its owner is filtered on remitted=false.
    "supplier_payments": ("app-bills", {"update", "delete"}),
    # A received document and a sent one (with the partner's receipt) are
    # evidence: their owner reads them; only the exchange writes them.
    "exchange_inbox": ("app-exchange", {"update", "delete"}),
    "exchange_outbox": ("app-exchange", {"update", "delete"}),
    "page_views": ("app-analytics", {"update", "delete"}),
    "pickup_slots": ("app-pickup", {"update", "delete"}),
    "project_access": ("app-projects", {"update"}),
    "promotion_redemptions": ("app-promotions", {"update", "delete"}),
    "promotions": ("app-promotions", {"update", "delete"}),
    "rates": ("app-finance", {"update", "delete"}),
    "receipt_lines": ("app-receiving", {"delete"}),
    "receipts": ("app-receiving", {"delete"}),
    "record_shares": ("app-share", {"update", "delete"}),
    "reorder_suggestions": ("app-catalog", {"delete"}),
    "return_authorizations": ("app-returns", {"delete"}),
    "scheduler_runs": ("system-dashboard", {"update", "delete"}),
    "sent_documents": ("app-documents", {"delete"}),
    "shipment_lines": ("app-shipping", {"delete"}),
    "shipments": ("app-shipping", {"delete"}),
    "subscriptions": ("app-billing", {"delete"}),
    "template_runs": ("app-runner", {"update", "delete"}),
    "usage_events": ("app-billing", {"update", "delete"}),
    "usage_summaries": ("app-billing", {"update", "delete"}),
    "value_account_counts": ("app-banking", {"update", "delete"}),
    "wallet_entries": ("app-billing", {"update", "delete"}),
    "wallets": ("app-billing", {"delete"}),
}

# Collections where, under legacy, the fallback is still the only thing
# granting an owner update or delete, and the package's text does not say
# whether that is meant: (collection, action, owner key). These were the 18
# UNDECIDED pairs. DRON A5 (owner decision, 2026-12-06: "under dron-1, no
# implicit owner fallback ... decide the 18 UNDECIDED pairs") decides them
# for dron-1, each the way that gives less access unless that breaks a
# stock package's working flow; none does, so every answer is REFUSED
# under dron-1, with the reason. Legacy is unchanged: the fallback still
# grants every one of them there (the tripwire below), and adding an
# opt-out for them would change a stock box's answers, which A5 is not.
# A package that wants its owners to keep one ships an `owner` rule for it.
REFUSED = "refused under dron-1"
FALLBACK_ONLY = {
    # Role-managed registries: the "owner" is whichever manager (or the
    # installer) created the row. role:manager's update rule is what lets an
    # operator mute or hide an entry; a former manager keeping edit and
    # delete on the rows they happened to create is the fallback, not a
    # decision. Nothing in app-nav, app-billing or app-timers writes these
    # through the engine: the installer and the role rules do.
    ("attention_sources", "update", "owner_id"):
        (REFUSED, "role:manager's update rule decides; the creator is not special"),
    ("attention_sources", "delete", "owner_id"):
        (REFUSED, "the installer registers and retires sources; no rule deletes one"),
    ("billing_plans", "update", "owner_id"):
        (REFUSED, "the price book is role:admin's (its rule); the creator is not special"),
    ("billing_plans", "delete", "owner_id"):
        (REFUSED, "plans are cited by subscriptions; only role:admin deletes"),
    ("nav_entries", "update", "owner_id"):
        (REFUSED, "role:manager's update rule decides; the creator is not special"),
    ("nav_entries", "delete", "owner_id"):
        (REFUSED, "the installer registers and retires entries; no rule deletes one"),
    ("rate_cards", "update", "owner_id"):
        (REFUSED, "setting a price is role:manager's (its rule); a former manager keeps nothing"),
    ("rate_cards", "delete", "owner_id"):
        (REFUSED, "rates are cited by time logs; no rule deletes one"),
    # No rules shipped at all: app-shop changes carts and their items in its
    # own actions (cart.py, checkout.py), which write in process and ask only
    # the require fences (Access.fenced / row_check), never the fallback, and
    # the record API never served them (no rule, so the collection-level 403).
    ("cart_items", "update", "owner_id"):
        (REFUSED, "app-shop's cart action changes items in process; nothing else should"),
    ("cart_items", "delete", "owner_id"):
        (REFUSED, "app-shop's cart action removes items in process; nothing else should"),
    ("carts", "update", "owner_id"):
        (REFUSED, "app-shop's actions change a cart (with expected_rev); nothing else should"),
    ("carts", "delete", "owner_id"):
        (REFUSED, "a cart is checked out or abandoned through app-shop, never deleted by its owner"),
    # The rule grants create/read/update and is silent about delete. A
    # submitted expense and the scan it cites are the evidence finance and
    # the year-end file trace back to; no flow deletes either.
    ("expenses", "delete", "owner_id"):
        (REFUSED, "spending is evidence once recorded; no stock flow deletes an expense"),
    ("scans", "delete", "owner_id"):
        (REFUSED, "a scan is the receipt an expense cites; no stock flow deletes one"),
    # A post may be created and read; the feed is the record of who said
    # what (claims and releases are new posts, not edits).
    ("feed_posts", "update", "owner_id"):
        (REFUSED, "the coordination feed is append-only: a correction is a new post"),
    ("feed_posts", "delete", "owner_id"):
        (REFUSED, "the coordination feed is append-only: a retraction is a new post"),
    ("shell_commands", "update", "owner_id"):
        (REFUSED, "a history entry records what was run; its owner may delete it (its rule), not rewrite it"),
    # A grantee removing their own grant (leaving a project). The one case
    # the record API served on a stock install, through the project owners'
    # delete rule letting every signed-in user past the collection-level
    # question; no package offers it as a flow. Revoking is the project
    # owner's (their rule).
    ("project_access", "delete", "user_id"):
        (REFUSED, "a grant is revoked by its project's owner; no stock flow lets a grantee leave"),
}
# The 18 pairs as they were listed before A5, so the decision above is seen
# to cover exactly them and nothing else.
UNDECIDED = set(FALLBACK_ONLY)


def _fallback_only_owner_writes(rules, schemas):
    """(collection, action, owner key) wherever a plain signed-in user gets
    update or delete on a row they own from the fallback and from no rule."""
    active = _full_policy(rules)
    me = permissions.PermissionSubject(user_id="u1")
    found = set()
    for collection, (_package, schema) in schemas.items():
        fields = [field.get("name") for field in schema.get("fields", [])]
        for key in (k for k in permissions.OWNER_KEYS if k in fields):
            row = {name: "__matches_no_filter__" for name in fields}
            row.update({k: "someone-else" for k in permissions.OWNER_KEYS if k in fields})
            row[key] = "u1"
            for action in ("update", "delete"):
                decision = permissions.check_permission(
                    me, action, policy=active, collection=collection, record=row)
                if decision.allowed and decision.reason == "record owner":
                    found.add((collection, action, key))
    return found


def test_the_shipped_opt_outs_are_exactly_the_audited_list():
    rules, schemas = _shipped()
    shipped = {}
    for package, rule in rules:
        if rule["principal"] != permissions.OWNER_FALLBACK:
            continue
        assert rule["effect"] == "deny" and rule.get("reason"), (package, rule)
        assert schemas[rule["collection"]][0] == package, (
            f"{package} opts out a collection it does not ship: {rule['collection']}")
        assert rule["collection"] not in shipped, f"two opt-outs for {rule['collection']}"
        shipped[rule["collection"]] = (package, set(rule["actions"]))
    assert shipped == OPTED_OUT


def test_no_shipped_opt_out_shadows_a_grant_the_same_package_makes():
    """An opt-out beside a grant for the same action would read as if the
    grant were withdrawn. It would not be (the grant wins), which is exactly
    why it must not be there to mislead.

    A grant with a row filter is the exception, and the reason the opt-out
    exists (test_an_explicit_grant_still_grants_what_the_opt_out_withholds):
    mileage_logs lets a driver delete their own DRAFT trips, and without the
    opt-out the fallback handed them every other trip of theirs too, the
    filter decorative. Beside a filtered grant the opt-out withdraws exactly
    the rows the filter leaves out, which is what it reads as."""
    rules, _schemas = _shipped()
    for collection, (package, actions) in OPTED_OUT.items():
        for other_package, rule in rules:
            if (rule.get("collection") == collection and rule["effect"] == "allow"
                    and rule["principal"] in ("registered", "owner", "public")
                    and not rule.get("row_filter", {}).keys() - {"owner_id", "user_id", "created_by"}):
                assert not actions & set(rule["actions"]), (collection, other_package, rule)


def test_every_owner_write_the_fallback_alone_grants_is_a_recorded_decision():
    """A tripwire. If this fails you added a collection whose rows carry an
    owner key, or took update/delete out of a grant, and the owner fallback
    now grants the owner that action with no rule saying so (in-object
    checks through object_access see it; so does the record API once any
    other rule for the action exists). Decide: ship an `owner_fallback`
    deny for it (and add it to OPTED_OUT), grant it explicitly, or add it to
    FALLBACK_ONLY with its dron-1 answer and the reason."""
    rules, schemas = _shipped()
    assert _fallback_only_owner_writes(rules, schemas) == UNDECIDED
    assert len(UNDECIDED) == 18


@pytest.mark.parametrize("pair", sorted(FALLBACK_ONLY), ids=lambda p: f"{p[0]}-{p[1]}")
def test_each_decided_pair_is_refused_to_the_owner_under_dron_1_and_unchanged_under_legacy(pair):
    """DRON A5, one test per pair: on a full install decided under dron-1,
    the owner of the row may not do it; under legacy the fallback still
    lets them (legacy is byte-for-byte what it was)."""
    collection, action, key = pair
    answer, why = FALLBACK_ONLY[pair]
    assert answer == REFUSED and why
    rules, schemas = _shipped()
    fields = [field.get("name") for field in schemas[collection][1].get("fields", [])]
    row = {name: "__matches_no_filter__" for name in fields}
    row.update({k: "someone-else" for k in permissions.OWNER_KEYS if k in fields})
    row[key] = "u1"
    me = permissions.PermissionSubject(user_id="u1")
    legacy = _full_policy(rules)
    assert permissions.check_permission(me, action, policy=legacy, collection=collection,
                                        record=row).reason == "record owner"
    dron_1 = dataclasses.replace(legacy, combining=permissions.COMBINING_DRON_1)
    evaluation = permissions.evaluate_permission(me, action, policy=dron_1, collection=collection, record=row)
    assert not evaluation.decision.allowed
    assert evaluation.trace.decided_by == "access_mode"
    fallback = next(step for step in evaluation.trace.steps if step.step == "owner_fallback")
    assert "legacy would have allowed it (record owner)" in fallback.detail


@pytest.mark.parametrize("collection", sorted(OPTED_OUT))
def test_on_a_full_install_the_owner_of_an_opted_out_row_cannot_change_it(collection):
    rules, schemas = _shipped()
    active = _full_policy(rules)
    _package, actions = OPTED_OUT[collection]
    fields = [field.get("name") for field in schemas[collection][1].get("fields", [])]
    me = permissions.PermissionSubject(user_id="u1")
    boss = permissions.PermissionSubject(user_id="boss", roles=("admin",))
    for key in (k for k in permissions.OWNER_KEYS if k in fields):
        row = {name: "__matches_no_filter__" for name in fields}
        row[key] = "u1"
        for action in sorted(actions):
            assert not permissions.check_permission(
                me, action, policy=active, collection=collection, record=row).allowed
            assert permissions.check_permission(
                boss, action, policy=active, collection=collection, record=row).allowed


# =============================================================================
# Through the real HTTP API, enforcement on, app-runner really installed
# =============================================================================

class Site:
    def __init__(self, tmp_path, monkeypatch, packages):
        self.data = tmp_path / "data"
        self.root = tmp_path / "objects"
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES"):
            monkeypatch.delenv(name, raising=False)
        for package in self._closure(packages):
            object_packages.install_package(
                package, root=PACKAGES_ROOT, base_dir=self.data, object_roots=[self.root])
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]

    @staticmethod
    def _closure(names):
        ordered = []

        def visit(name):
            if name in ordered:
                return
            manifest = json.loads((PACKAGES_ROOT / name / "dbbasic-package.json").read_text())
            for dep in manifest.get("dependencies", []):
                visit(dep if isinstance(dep, str) else dep["id"])
            ordered.append(name)

        for name in names:
            visit(name)
        return ordered

    def user(self, user_id, roles=()):
        object_identity.create_user({"user_id": user_id, "roles": list(roles)}, base_dir=self.data)
        session = object_identity.create_session({"user_id": user_id}, base_dir=self.data)
        return [("authorization", f"Bearer {session['token']}")]

    def create(self, collection, record):
        return object_records.create_collection_record(
            collection, record, base_dir=self.data, preserve_read_only=True)

    def row(self, collection, record_id):
        return object_records.get_collection_record(collection, record_id, base_dir=self.data)

    def add_rule(self, rule):
        payload = permissions.policy_to_dict(object_permission_store.load_policy(self.data))
        payload["rules"].append(rule)
        object_permission_store.replace_policy(payload, self.data)

    def drop_opt_outs(self, collection):
        """The policy as it was before the opt-out shipped."""
        payload = permissions.policy_to_dict(object_permission_store.load_policy(self.data))
        payload["rules"] = [rule for rule in payload["rules"]
                            if not (rule["principal"] == permissions.OWNER_FALLBACK
                                    and rule.get("collection") == collection)]
        object_permission_store.replace_policy(payload, self.data)

    def call(self, path, method="GET", payload=None, headers=()):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        scope_headers = [(b"accept", b"application/json"), (b"content-type", b"application/json")]
        scope_headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": method, "path": path, "query_string": b"",
                 "headers": scope_headers, "client": ("127.0.0.1", 12345)}
        asyncio.run(object_server.app(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], json.loads(raw.decode("utf-8"))


RUN = "/collections/template_runs/records/run-1"


@pytest.fixture
def runner(tmp_path, monkeypatch):
    site = Site(tmp_path, monkeypatch, ["app-runner"])
    site.alice = site.user("alice")
    site.create("templates", {"id": "t1", "name": "T", "body": "b", "handler": "echo",
                              "owner_id": "alice"})
    site.create("template_runs", {
        "id": "run-1", "template_id": "t1", "template_name": "T", "handler": "echo",
        "status": "succeeded", "price_cents": "500", "owner_id": "alice", "output": "ORIGINAL"})
    status, flags = site.call("/permissions/status", headers=site.admin)
    assert status == 200 and flags["permissions"]["enforcement_enabled"], flags
    return site


SUPPORT_RULE = {"effect": "allow", "principal": "role:support", "actions": ["update", "delete"],
                "collection": "template_runs", "row_filter": {"status": "needs_review"},
                "reason": "support settles the runs that are waiting on a person"}


def test_a_runs_owner_cannot_update_or_delete_it_through_the_api(runner):
    """The reported case. It is refused on a stock install with or without
    the opt-out, by the collection-level question the record API asks before
    it looks the record up -- so this pins the answer, not the fix."""
    status, body = runner.call(RUN, "PUT", {"output": "FORGED"}, runner.alice)
    assert status == 403, body
    status, body = runner.call(RUN, "DELETE", headers=runner.alice)
    assert status == 403, body
    assert runner.row("template_runs", "run-1")["output"] == "ORIGINAL"

    runner.drop_opt_outs("template_runs")
    assert runner.call(RUN, "PUT", {"output": "FORGED"}, runner.alice)[0] == 403
    assert runner.call(RUN, "DELETE", headers=runner.alice)[0] == 403
    # The owner still reads their run.
    status, body = runner.call(RUN, headers=runner.alice)
    assert status == 200 and body["record"]["output"] == "ORIGINAL"


def test_another_rule_for_the_action_does_not_reopen_the_owners_own_rows(runner):
    """Where the fallback did reach the API: one allow rule for update lets
    its role through the collection-level question, and for a row the rule's
    filter does not cover the record-level check fell through to "record
    owner". A support user could rewrite the output and price of their own
    settled run, and delete it."""
    runner.add_rule(SUPPORT_RULE)
    owner_in_support = runner.user("sam", roles=["support"])
    runner.create("template_runs", {
        "id": "run-sam", "template_id": "t1", "template_name": "T", "handler": "echo",
        "status": "succeeded", "price_cents": "500", "owner_id": "sam", "output": "ORIGINAL"})
    path = "/collections/template_runs/records/run-sam"

    status, body = runner.call(path, "PUT", {"output": "FORGED", "price_cents": "0"},
                               owner_in_support)
    assert status == 403, body
    status, body = runner.call(path, "DELETE", headers=owner_in_support)
    assert status == 403, body
    assert runner.row("template_runs", "run-sam")["output"] == "ORIGINAL"
    assert runner.row("template_runs", "run-sam")["price_cents"] == "500"


def test_without_the_opt_out_that_same_request_went_through(runner):
    """The control for the test above: same box, the opt-out taken back out.
    Neither a read-only field nor the status transition guard stops it --
    output and price_cents are ordinary fields and status is not touched."""
    runner.add_rule(SUPPORT_RULE)
    runner.drop_opt_outs("template_runs")
    owner_in_support = runner.user("sam", roles=["support"])
    runner.create("template_runs", {
        "id": "run-sam", "template_id": "t1", "template_name": "T", "handler": "echo",
        "status": "succeeded", "price_cents": "500", "owner_id": "sam", "output": "ORIGINAL"})
    path = "/collections/template_runs/records/run-sam"

    status, body = runner.call(path, "PUT", {"output": "FORGED", "price_cents": "0"},
                               owner_in_support)
    assert status == 200, body
    assert runner.row("template_runs", "run-sam")["output"] == "FORGED"
    assert runner.call(path, "DELETE", headers=owner_in_support)[0] == 200


def test_the_explicit_grant_beside_the_opt_out_still_works_through_the_api(runner):
    """The legitimate path the support rule was written for."""
    runner.add_rule(SUPPORT_RULE)
    support = runner.user("sam", roles=["support"])
    runner.create("template_runs", {
        "id": "run-review", "template_id": "t1", "template_name": "T", "handler": "echo",
        "status": "needs_review", "price_cents": "500", "owner_id": "alice"})
    status, body = runner.call("/collections/template_runs/records/run-review", "PUT",
                               {"error": "checked with the provider"}, support)
    assert status == 200, body
    assert runner.row("template_runs", "run-review")["error"] == "checked with the provider"


def test_an_admin_and_an_in_process_writer_still_change_a_run(runner):
    status, body = runner.call(RUN, "PUT", {"error": "operator note"}, runner.admin)
    assert status == 200, body
    boss = runner.user("boss", roles=["admin"])
    status, body = runner.call(RUN, "PUT", {"error": "second note"}, boss)
    assert status == 200, body
    # What the runner and the sweeper do: storage, no permission question.
    object_records.update_collection_record(
        "template_runs", "run-1", {"output": "REWRITTEN BY THE RUNNER"}, base_dir=runner.data)
    assert runner.row("template_runs", "run-1")["output"] == "REWRITTEN BY THE RUNNER"
    assert runner.call(RUN, "DELETE", headers=runner.admin)[0] == 200


def test_the_owner_still_settles_their_own_needs_review_run_through_the_action(runner):
    """The owner's one legitimate way to move a run: action_resolve_run asks
    the engine whether they may READ it, then writes in process."""
    runner.create("wallets", {"id": "w-alice", "owner_id": "alice", "kind": "balance"})
    runner.create("template_runs", {
        "id": "run-review", "template_id": "t1", "template_name": "T", "handler": "echo",
        "status": "needs_review", "price_cents": "500", "wallet_id": "w-alice",
        "owner_id": "alice"})
    status, body = runner.call("/objects/action_resolve_run", "POST",
                               {"run_id": "run-review", "decision": "charge"}, runner.alice)
    assert status == 200, body
    assert runner.row("template_runs", "run-review")["status"] == "succeeded"


def test_an_object_asking_the_engine_gets_the_same_refusal(runner):
    """object_access has no collection-level first question, so before the
    opt-out it told any page or action that the owner may update and delete
    their run -- the answer hooks and actions are now being written to
    trust."""
    run = runner.row("template_runs", "run-1")
    owner = object_access.Access({"user_id": "alice"}, base_dir=runner.data)
    assert owner.can("read", "template_runs", run)
    assert not owner.can("update", "template_runs", run)
    assert not owner.can("delete", "template_runs", run)
    assert owner.get("template_runs", "run-1", action="update") is None
    boss = object_access.Access({"user_id": "ops", "roles": ["admin"]}, base_dir=runner.data)
    assert boss.can("update", "template_runs", run) and boss.can("delete", "template_runs", run)

    runner.drop_opt_outs("template_runs")
    before = object_access.Access({"user_id": "alice"}, base_dir=runner.data)
    assert before.can("update", "template_runs", run) and before.can("delete", "template_runs", run)


def test_a_wallet_entry_is_not_its_owners_to_change(tmp_path, monkeypatch):
    """Money never mutates (docs/logic-decisions.md #3): the ledger's own
    rule says "No create/update/delete", and the engine now agrees."""
    site = Site(tmp_path, monkeypatch, ["app-billing"])
    alice = site.user("alice")
    site.create("wallets", {"id": "w1", "owner_id": "alice", "kind": "balance"})
    entry = site.create("wallet_entries", {
        "id": "e1", "wallet_id": "w1", "amount_minor": "-500", "kind": "debit",
        "owner_id": "alice"})
    path = "/collections/wallet_entries/records/e1"
    assert site.call(path, headers=alice)[0] == 200
    assert site.call(path, "PUT", {"amount_minor": "500"}, alice)[0] == 403
    assert site.call(path, "DELETE", headers=alice)[0] == 403
    owner = object_access.Access({"user_id": "alice"}, base_dir=site.data)
    assert owner.can("read", "wallet_entries", entry)
    assert not owner.can("update", "wallet_entries", entry)
    assert not owner.can("delete", "wallet_entries", entry)
    assert not owner.can("delete", "wallets", site.row("wallets", "w1"))
    # The owner's explicit grant on the wallet itself is untouched.
    assert owner.can("update", "wallets", site.row("wallets", "w1"))
    assert site.row("wallet_entries", "e1")["amount_minor"] == "-500"


def test_a_grantee_cannot_raise_their_own_project_grant(tmp_path, monkeypatch):
    """project_access names the grantee in `user_id`, which made the grantee
    the row's owner: read -> write on their own grant was one update away
    from anything that asked the engine."""
    site = Site(tmp_path, monkeypatch, ["app-projects"])
    site.user("bob")
    site.create("projects", {"id": "p1", "name": "P", "owner_id": "alice"})
    grant = site.create("project_access", {
        "id": "g1", "project_id": "p1", "user_id": "bob", "permission": "read"})
    grantee = object_access.Access({"user_id": "bob"}, base_dir=site.data)
    assert grantee.can("read", "project_access", grant)
    assert not grantee.can("update", "project_access", grant)
    site.drop_opt_outs("project_access")
    assert object_access.Access({"user_id": "bob"}, base_dir=site.data).can(
        "update", "project_access", grant)
