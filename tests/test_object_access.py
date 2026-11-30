"""object_access: the permission engine asked from inside an object.

Two halves. The unit half pins what the helper itself promises (an
identity is the four fields the server sets and nothing else; no identity
is anonymous; an unreadable policy refuses everybody; missing and refused
are one answer). The end-to-end half is the legitimate path for every page
and action the 2026-11-28 access-control findings closed: the owner and an
admin still get through, a guest with the order's token still gets through,
and a stranger gets the same answer as a mistyped id. The refusals
themselves are pinned in tests/test_findings_access_control.py; these are
the "and we did not just lock everybody out" half.

Everything runs the real ASGI app in process with enforcement on (the
harness from test_findings_access_control), so a fix that only worked
because the HTTP layer happened to refuse first would not pass here.
"""

from __future__ import annotations

import json

import pytest

import object_access
import object_permission_store
import object_records
from test_findings_access_control import (  # noqa: F401  (make_site is a fixture)
    _json,
    _page_text,
    _seed_orders,
    _seed_shipped_order,
    _seed_thread,
    _template,
    make_site,
)


# =============================================================================
# The helper
# =============================================================================

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read", "update"],
         "collection": "things", "row_filter": {"owner_id": "$user_id"}},
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "things", "row_filter": {"is_public": "true"}},
    ],
}


@pytest.fixture
def things(tmp_path):
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "things.json").write_text(json.dumps({
        "name": "things", "fields": [{"name": "id"}, {"name": "owner_id"},
                                     {"name": "is_public"}]}))
    object_permission_store.replace_policy(POLICY, data)
    for record in ({"id": "t-ann", "owner_id": "ann", "is_public": "false"},
                   {"id": "t-pub", "owner_id": "bob", "is_public": "true"},
                   {"id": "t-bob", "owner_id": "bob", "is_public": "false"}):
        object_records.create_collection_record("things", record, base_dir=data)
    return data


def test_an_identity_is_the_four_fields_the_server_sets_and_nothing_else(things):
    """`is_admin` is not something the server puts in _identity; honouring
    it would make a payload key an authority. Roles are the one mechanism."""
    flagged = object_access.Access({"user_id": "eve", "is_admin": True}, base_dir=things)
    assert not flagged.is_admin
    assert flagged.get("things", "t-bob") is None
    admin = object_access.Access({"user_id": "ops", "roles": ["admin"]}, base_dir=things)
    assert admin.is_admin
    assert admin.get("things", "t-bob")["id"] == "t-bob"


def test_no_identity_is_anonymous_and_sees_nothing(things):
    for identity in (None, {}, "not-a-mapping", {"user_id": ""}, {"user_id": None}):
        access = object_access.Access(identity, base_dir=things)
        assert not access.signed_in
        assert access.get("things", "t-ann") is None
        assert access.get("things", "t-pub") is None


def test_a_role_given_as_a_bare_string_is_not_split_into_letters(things):
    access = object_access.Access({"user_id": "eve", "roles": "admin"}, base_dir=things)
    assert access.subject.roles == () and not access.is_admin


def test_the_owner_and_the_rules_decide_exactly_as_the_api_would(things):
    ann = object_access.Access({"user_id": "ann"}, base_dir=things)
    assert ann.get("things", "t-ann")["id"] == "t-ann"
    assert ann.get("things", "t-pub")["id"] == "t-pub"          # is_public rule
    assert ann.get("things", "t-bob") is None
    assert ann.get("things", "t-pub", action="update") is None   # read-only rule
    rows = object_records.read_collection_records("things", base_dir=things)
    assert [r["id"] for r in ann.visible("things", rows)] == ["t-ann", "t-pub"]


def test_missing_and_refused_are_the_same_answer(things):
    ann = object_access.Access({"user_id": "ann"}, base_dir=things)
    assert ann.get("things", "t-bob") is None
    assert ann.get("things", "no-such-thing") is None
    assert ann.get("things", "") is None
    assert ann.get("no_such_collection", "x") is None


def test_an_unreadable_policy_refuses_everybody_admins_included(things):
    """Without the policy there is no way to know who the admin roles are,
    so the fail-closed answer is no for everyone."""
    (things / "permissions" / "policy.json").write_text("{not json")
    for identity in ({"user_id": "ann"}, {"user_id": "ops", "roles": ["admin"]}):
        access = object_access.Access(identity, base_dir=things)
        assert access.policy is None and not access.is_admin
        assert access.get("things", "t-ann") is None
        assert access.visible("things", [{"id": "t-ann", "owner_id": "ann"}]) == []


def test_no_policy_file_still_lets_the_owner_and_an_admin_in(tmp_path):
    """A box that never wrote a policy uses the conservative default (no
    grants): the engine's owner fallback and admin role still apply, the
    way they do for the API."""
    data = tmp_path / "data"
    data.mkdir()
    row = {"id": "x", "owner_id": "ann"}
    assert object_access.Access({"user_id": "ann"}, base_dir=data).can("read", "c", row)
    assert object_access.Access({"user_id": "o", "roles": ["admin"]},
                                base_dir=data).can("update", "c", row)
    assert not object_access.Access({"user_id": "bob"}, base_dir=data).can("read", "c", row)


# =============================================================================
# The legitimate paths, end to end
# =============================================================================

def _boss(site):
    return site.user("boss", roles=["admin"])


def test_an_admin_still_opens_any_kitchen_ticket(make_site):
    site = make_site("app-kitchen")
    boss = _boss(site)
    _seed_orders(site)
    page = site.call("/kitchen/so-1/ticket", headers=boss, html=True)
    assert page.status == 200 and "ALICE-PRIVATE-NOTE" in page.body.decode()


def test_an_admin_still_reads_any_dropship_margin(make_site):
    site = make_site("app-orders")
    boss = _boss(site)
    _seed_orders(site)
    for order_id in ("so-1", "po-1"):     # it works from either end
        page = site.call(f"/orders/{order_id}/margin", headers=boss, html=True)
        assert page.status == 200 and "12.00 USD" in _page_text(page)


def test_a_sale_whose_purchase_order_the_caller_cannot_read_shows_no_vendor_cost(make_site):
    """Owner of the sale, not of the vendor-side purchase order: the
    vendor's price is exactly what is being protected, so the page says
    there is no pair rather than printing it."""
    site = make_site("app-orders")
    alice = site.user("alice")
    _seed_orders(site)
    object_records.update_collection_record(
        "orders", "po-1", {"owner_id": "vendor-desk"}, base_dir=site.data)
    page = site.call("/orders/so-1/margin", headers=alice, html=True)
    assert page.status == 409
    assert "8.00 USD" not in _page_text(page) and "Alice Secret Supplier" not in _page_text(page)


def test_an_admin_still_opens_any_receiving_sheet(make_site):
    site = make_site("app-receiving")
    boss = _boss(site)
    _seed_orders(site)
    page = site.call("/purchase-orders/po-1/receive", headers=boss, html=True)
    assert page.status == 200 and "Alice Secret Supplier" in page.body.decode()


def test_the_return_form_still_opens_for_the_owner_an_admin_and_the_token(make_site):
    site = make_site("app-returns")
    alice, boss, bob = site.user("alice"), _boss(site), site.user("bob")
    _seed_shipped_order(site)
    for headers, query in ((alice, ""), (boss, ""), ([], "token=tok-alice-5")):
        page = site.call("/returns/so-5", headers=headers, html=True, query=query)
        assert page.status == 200 and "Carol Customer" in page.body.decode(), (headers, query)
    # A signed-in account holding the link is NOT let in by it (app-returns
    # 0.6.3): the token is a guest's credential, and a session acts as the
    # person it names. It used to be ("a guest who has an account"), and any
    # account with a buyer's forwarded link got an RMA authorized in its own
    # name. The refusal says how the buyer gets in: signed out.
    page = site.call("/returns/so-5", headers=bob, html=True, query="token=tok-alice-5")
    assert page.status == 404 and "Carol Customer" not in page.body.decode()
    assert "sign out" in page.body.decode()
    # And a stranger's refusal is the same page as a mistyped id.
    refused = site.call("/returns/so-5", headers=bob, html=True)
    missing = site.call("/returns/no-such-order", headers=bob, html=True)
    assert refused.status == missing.status == 404
    assert _page_text(refused) == _page_text(missing)


@pytest.mark.parametrize("who", ["owner", "admin", "guest-token"])
def test_a_return_can_still_be_raised_by_the_owner_an_admin_and_the_token_holder(
        make_site, who):
    site = make_site("app-returns")
    alice, boss = site.user("alice"), _boss(site)
    _seed_shipped_order(site)
    headers, payload = {"owner": (alice, {}), "admin": (boss, {}),
                        "guest-token": ([], {"token": "tok-alice-5"})}[who]
    response = site.call("/returns/so-5", method="POST", headers=headers, html=True,
                         payload={"reason": "damaged", "qty_sl-1": "1", **payload})
    assert response.status == 200, _page_text(response)[-300:]
    inbound = [s for s in site.rows("shipments")
               if s["order_id"] == "so-5" and s["direction"] == "inbound"]
    assert len(inbound) == 1
    assert inbound[0]["owner_id"] == "alice"       # the order's owner, whoever asked


def test_an_admin_can_still_confirm_anyones_scan_and_it_lands_in_their_books(make_site):
    site = make_site("app-intake", "app-finance")
    site.user("alice")
    boss = _boss(site)
    site.create("scans", {
        "id": "scan-a", "filename": "a.jpg", "status": "extracted",
        "extracted": json.dumps({"vendor": "V", "total_cents": 4200, "date": "2026-11-01"}),
        "ocr_engine": "test", "owner_id": "alice"})
    done = site.execute("action_confirm_scan",
                        {"scan_id": "scan-a", "amount_cents": "4200",
                         "description": "by the bookkeeper", "owner_id": "boss"}, boss)
    assert done.status == 200, done.body[:200]
    assert [e["owner_id"] for e in site.rows("expenses")] == ["alice"]


def test_an_admin_can_still_resolve_anyones_dispute(make_site):
    site = make_site("app-disputes")
    site.user("alice")
    boss = _boss(site)
    site.create("disputes", {"id": "d-1", "kind": "other", "summary": "a dispute",
                             "status": "open", "owner_id": "alice"})
    done = site.execute("action_resolve_dispute",
                        {"dispute_id": "d-1", "resolution_kind": "no_action",
                         "note": "closed by support"}, boss)
    assert done.status == 200, done.body[:200]
    assert site.row("disputes", "d-1")["status"] == "resolved"


def test_a_public_template_can_still_be_run_by_anyone_signed_in(make_site):
    site = make_site("app-runner")
    bob = site.user("bob")
    _template(site, "tpl-shared", "alice", public="true")
    ok = site.execute("action_run_template", {"template_id": "tpl-shared"}, bob)
    assert ok.status == 200 and _json(ok)["status"] == "queued"
    run = site.row("template_runs", _json(ok)["run_id"])
    assert run["owner_id"] == "bob"                 # the run is the runner's


def test_an_admin_still_reads_every_template_run(make_site):
    site = make_site("app-runner")
    alice, bob, boss = site.user("alice"), site.user("bob"), _boss(site)
    _template(site, "tpl-a", "alice")
    _template(site, "tpl-b", "bob")
    ids = {_json(site.execute("action_run_template", {"template_id": t}, who))["run_id"]
           for t, who in (("tpl-a", alice), ("tpl-b", bob))}
    listing = site.call("/collections/template_runs/records", headers=boss)
    assert {r["id"] for r in _json(listing)["records"]} == ids


def test_an_agent_still_sees_its_own_spend(make_site):
    """The ledger is keyed by the agent id; the agent's own session may read
    it through the API, so the board shows it the spend."""
    site = make_site("app-agents", "app-billing")
    agent = site.user("agent-x")
    site.create("agent_registry", {
        "agent_id": "agent-x", "label": "Agent X", "status": "active",
        "spend_cap_minor": "1000", "owner_id": "alice"})
    site.create("wallets", {"id": "w-agent", "owner_id": "agent-x", "kind": "balance"})
    site.create("wallet_entries", {"wallet_id": "w-agent", "amount_minor": "-1500",
                                   "kind": "debit", "owner_id": "agent-x"})
    board = _json(site.call("/agents.json", headers=agent))
    assert board["agents"][0]["spend"]["committed_minor"] == 1500
    assert board["over_cap"] == ["agent-x"]


def test_an_author_still_sees_their_own_moderated_comment_and_its_status(make_site):
    site = make_site("app-thread")
    alice = site.user("alice")
    _seed_thread(site)
    listing = site.call("/collections/thread_comments/records", headers=alice,
                        query="parent_collection=notes&parent_id=n1")
    by_id = {r["id"]: r for r in _json(listing)["records"]}
    assert set(by_id) == {"c-ok", "c-removed", "c-flagged", "c-pending"}
    assert by_id["c-removed"]["status"] == "removed"
    assert by_id["c-removed"]["owner_id"] == "alice"


def test_a_moderator_reads_every_comment_and_another_user_only_published_ones(make_site):
    site = make_site("app-thread")
    mod, bob = site.user("mod", roles=["moderator"]), site.user("bob")
    _seed_thread(site)
    seen = {}
    for name, headers in (("mod", mod), ("bob", bob)):
        listing = site.call("/collections/thread_comments/records", headers=headers,
                            query="parent_collection=notes&parent_id=n1")
        seen[name] = {r["id"] for r in _json(listing)["records"]}
    assert seen["mod"] == {"c-ok", "c-removed", "c-flagged", "c-pending"}
    assert seen["bob"] == {"c-ok"}


def test_a_comment_written_before_moderation_existed_is_still_readable(make_site):
    """A blank status is what the schema defaults to published (every write
    path stamps the default, so a blank only exists in a row put in the
    file some other way, e.g. an import); it must not vanish for everyone
    else. Appended raw, the only way such a row exists."""
    site = make_site("app-thread")
    bob = site.user("bob")
    site.create("thread_comments", {"id": "c-seed", "parent_collection": "other",
                                    "parent_id": "x", "body": "makes the file",
                                    "owner_id": "alice"})
    path = site.data / "collections" / "thread_comments" / "records.tsv"
    header = path.read_text().splitlines()[0].split("\t")
    row = {"id": "c-old", "parent_collection": "notes", "parent_id": "n1",
           "body": "from before", "owner_id": "alice", "status": ""}
    with path.open("a") as handle:
        handle.write("\t".join(row.get(name, "") for name in header) + "\n")
    assert site.row("thread_comments", "c-old")["status"] == ""
    listing = site.call("/collections/thread_comments/records", headers=bob,
                        query="parent_collection=notes&parent_id=n1")
    assert [r["id"] for r in _json(listing)["records"]] == ["c-old"]
