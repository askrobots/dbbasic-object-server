"""Three page objects became view records; a viewer must see and be able to do
exactly what the pages let them.

/payments (app-payments 0.6.0), /calendar (app-events 0.2.0) and /forum
(app-forum 0.3.0) were hand-written page objects (81, 100 and 137 lines of
chrome around the shared list and form generators, with no rule in them). They
are now seeded `views` rows served by site_view_render. Deleting a page is only
safe if nothing the page did is lost, and the thing most worth losing nothing
of is ACCESS: pages were the source of most access bugs, because a page that
reads storage itself is its own gate. These pages never did -- every row they
showed came from /collections/<c>/records under the viewer's own session -- so
the claim to prove is that the generated view asks for the same rows, as the
same viewer, and offers the same actions.

How the comparison works. Both the old pages and the view renderer are shells:
the rows are fetched by the browser. So the equivalence is taken in three
parts, for the owner, another user, an admin and an anonymous visitor:

  1. What the page ASKS for (the old page rendered from the commit that still
     had it, `git show b014147:<path>`, run in-process with the viewer's
     identity; the new page fetched from the real ASGI app and its view record
     read back as the viewer): which collections are listed, whether the viewer
     id is passed (it decides which rows get Edit/Delete), the search box, the
     sort select, the row-link pattern, and which collection each Add form
     writes to.
  2. What the engine ANSWERS to that ask for that viewer (the one request both
     generators make), which is the access claim: a view can never show a row
     the record API would refuse, because it has no other way to get one.
  3. What the viewer may DO with what they see: the row actions the generator
     offers (own rows only), and the engine's verdict on each, including the
     ones it refuses (a payment is never deleted, whatever the page offers).

Differences that are deliberate are asserted too, so they cannot grow:
signed-out visitors got a sign-in sentence from the payments and calendar
pages and now get the empty frame of the same view (the engine still returns
them nothing); the forum Add buttons were hidden from visitors and are now
shown (the engine still refuses the write).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_findings_access_control import (  # noqa: F401  (make_site is a fixture)
    ADMIN_TOKEN, ROOT, Site, _json, _text, make_site, precondition)

BASELINE = "b014147"      # the last tree that still shipped the three page objects

PAGES = {
    "payments": {
        "package": "app-payments", "url": "/payments",
        "old": "packages/app-payments/objects/site/payments.py",
        "view": "view_payments", "collections": ["payments"],
    },
    "calendar": {
        "package": "app-events", "url": "/calendar",
        "old": "packages/app-events/objects/site/calendar.py",
        "view": "view_calendar", "collections": ["events"],
    },
    "forum": {
        "package": "app-forum", "url": "/forum",
        "old": "packages/app-forum/objects/site/forum.py",
        "view": "view_forum", "collections": ["forum_categories", "forum_topics"],
    },
}


# -- the old page ------------------------------------------------------------

def _old_source(page):
    if shutil.which("git") is None:
        pytest.skip("no git to read the retired page from")
    shown = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASELINE}:{PAGES[page]['old']}"],
                           capture_output=True, text=True, timeout=60)
    if shown.returncode != 0:
        pytest.skip(f"{BASELINE} is not in this checkout's history: {shown.stderr.strip()[:120]}")
    return shown.stdout


def _render_old(page, user_id):
    """Run the retired page's GET with the viewer's identity, as the server would
    (it supplies `_logger`; the page reads nothing else)."""
    namespace = {"_logger": SimpleNamespace(info=lambda *a, **k: None)}
    exec(compile(_old_source(page), PAGES[page]["old"], "exec"), namespace)
    identity = {"user_id": user_id} if user_id else {}
    return namespace["GET"]({"_identity": identity})["body"]


def _old_facts(html):
    """What the old page's script asks the generators for, read from its HTML."""
    owner = re.search(r"const OWNER_ID = ('(?:[^']*)'|\"(?:[^\"]*)\");", html)
    viewer = owner.group(1).strip("'\"") if owner else ""
    lists = []
    for collection, cfg in re.findall(r'dbbasicList\("(\w+)", (\{.*?\})\);', html, flags=re.S):
        href = re.search(r'href: \(r\) => "([^"]*)" \+ r\.id', cfg)
        lists.append({
            "collection": collection,
            "owner": "owner: OWNER_ID" in cfg and bool(viewer),   # an empty id matches no row
            "search": "search:" in cfg,
            "sort": "sort:" in cfg,
            "href": (href.group(1) + "{id}") if href else None,
        })
    forms = set(re.findall(r'dbbasicForm\("(\w+)"', html))
    # The calendar's quick-add posts to the records API itself.
    forms |= set(re.findall(r'fetch\("/collections/(\w+)/records"', html))
    return {
        "viewer": viewer,
        "gated": "to see" in html and "dbbasicList" not in html,   # the sign-in sentence
        "lists": lists,
        "add_forms": forms,
        # An Add button is what lets a viewer open one of those forms. The
        # calendar's quick-add strip is always open, so it counts as one.
        "add_buttons": len(re.findall(r'<button[^>]*id="add\w*"', html))
        + (1 if 'id="capture-form"' in html else 0),
    }


# -- the new page -------------------------------------------------------------

def _new_facts(site, page, headers):
    """The same facts from the real page: GET the route, read the shell's viewer
    and view ids, then read the view record AS THE VIEWER (the renderer does)."""
    spec = PAGES[page]
    response = site.call(spec["url"], headers=headers, html=True)
    assert response.status == 200, (response.status, _text(response)[:200])
    html = _text(response)
    view_id = re.search(r"const VIEW_ID = '([^']*)'", html).group(1)
    viewer = re.search(r"const VIEWER_ID = '([^']*)'", html).group(1)
    assert view_id == spec["view"]
    record = site.call(f"/collections/views/records/{view_id}", headers=headers)
    assert record.status == 200, "the view must be readable by every viewer"
    blocks = json.loads(_json(record)["record"]["blocks"])
    lists, forms = [], set()
    for block in blocks:
        assert block["kind"] == "list"
        lists.append({
            "collection": block["collection"],
            "owner": bool(block.get("owner_scoped")) and bool(viewer),
            "search": bool(block.get("search")),
            "sort": bool(block.get("sort")),
            "href": block.get("href_template"),
        })
        if block.get("add"):
            forms.add(block["collection"])
    return {"viewer": viewer, "lists": lists, "add_forms": forms, "blocks": blocks}


# -- data ---------------------------------------------------------------------

def _seed(site, page):
    """alice owns one row of each collection, bob one, nobody else any."""
    if page == "payments":
        site.create("invoices", {"id": "inv-x", "number": "INV-X", "customer_name": "Cust", "status": "sent", "total_cents": "10000", "owner_id": "alice"})
        for pid, owner in (("pay-alice", "alice"), ("pay-bob", "bob")):
            site.create("payments", {"id": pid, "invoice_id": "inv-x", "amount_cents": "1000",
                                     "method": "cash", "received_on": "2026-11-01", "status": "received", "owner_id": owner})
    elif page == "calendar":
        for eid, owner in (("ev-alice", "alice"), ("ev-bob", "bob")):
            site.create("events", {"id": eid, "title": f"{owner}'s event", "purpose": "meeting",
                                   "starts_at": "2026-12-01T10:00:00", "owner_id": owner})
    else:
        for cid, owner in (("cat-alice", "alice"), ("cat-bob", "bob")):
            site.create("forum_categories", {"id": cid, "name": f"{owner} cat", "slug": cid,
                                             "owner_id": owner})
        for tid, owner in (("top-alice", "alice"), ("top-bob", "bob")):
            site.create("forum_topics", {"id": tid, "category_id": "cat-alice", "title": f"{owner} topic",
                                         "content": "c", "views": "3", "is_pinned": "true",
                                         "owner_id": owner})


def _rows(site, collection, headers):
    """The one request both generators make for a list."""
    response = site.call(f"/collections/{collection}/records", headers=headers, query="limit=500")
    if response.status != 200:
        return response.status
    return sorted(r["id"] for r in _json(response)["records"])


def _offered_actions(rows_by_id, owners, viewer):
    """The generator offers Edit/Delete on a row only when both the viewer id
    and the row's owner_id are present and equal (list.py isMine)."""
    return sorted(i for i, owner in owners.items() if viewer and owner and owner == viewer and i in rows_by_id)


@pytest.fixture
def world(make_site):
    def build(page):
        site = make_site(PAGES[page]["package"])
        site.viewers = {
            "alice": site.user("alice"), "bob": site.user("bob"),
            "admin": site.admin, "anonymous": [],
        }
        _seed(site, page)
        return site
    return build


VIEWERS = ["alice", "bob", "admin", "anonymous"]


# =============================================================================
# 1 + 2 + 3. the equivalence, per page and viewer
# =============================================================================

@pytest.mark.parametrize("page", list(PAGES))
def test_the_view_asks_for_what_the_page_asked_for_as_the_same_viewer(world, page):
    site = world(page)
    for who in VIEWERS:
        headers = site.viewers[who]
        new = _new_facts(site, page, headers)
        old = _old_facts(_render_old(page, new["viewer"] or None))
        if old["gated"]:
            # Signed-out payments/calendar: the old page requested nothing at all.
            # The new one requests the lists; the next test shows the engine
            # answers a visitor with nothing, so the visible result is the same.
            assert who == "anonymous" and not old["lists"]
            continue
        assert old["viewer"] == new["viewer"], who
        assert new["lists"] == old["lists"], who
        assert new["add_forms"] == old["add_forms"], who
        new_buttons = sum(1 for lst in new["blocks"] if lst.get("add"))
        if who == "anonymous":
            # Deliberate: the forum hid its Add buttons from visitors; the view
            # shows them (test_forum_visitors_read_everything... pins the refusal).
            assert (old["add_buttons"], new_buttons) == (0, 2)
        else:
            assert old["add_buttons"] == new_buttons, who


@pytest.mark.parametrize("page", list(PAGES))
def test_every_viewer_is_shown_exactly_the_rows_the_record_api_gives_them(world, page):
    site = world(page)
    expected = {
        "payments": {"alice": ["pay-alice"], "bob": ["pay-bob"],
                     "admin": ["pay-alice", "pay-bob"], "anonymous": 403},
        "calendar": {"alice": ["ev-alice"], "bob": ["ev-bob"],
                     "admin": ["ev-alice", "ev-bob"], "anonymous": 403},
        "forum": {w: ["top-alice", "top-bob"] for w in VIEWERS},
    }[page]
    for collection in PAGES[page]["collections"]:
        for who in VIEWERS:
            got = _rows(site, collection, site.viewers[who])
            want = expected[who] if collection in ("payments", "events", "forum_topics") else (
                ["cat-alice", "cat-bob"])
            if want == 403:
                assert got in (401, 403), (collection, who, got)
            else:
                assert got == want, (collection, who, got)


@pytest.mark.parametrize("page", list(PAGES))
def test_the_signed_out_difference_is_cosmetic_the_visitor_still_gets_no_data(world, page):
    """The old payments/calendar pages replaced themselves with a sign-in
    sentence for a visitor; the view shows its frame and the engine returns the
    list nothing. Same data, different words -- and the forum, which is public
    read, shows a visitor the same rows in both."""
    site = world(page)
    old = _old_facts(_render_old(page, None))
    new = _new_facts(site, page, [])
    private = page in ("payments", "calendar")
    assert old["gated"] is private
    for collection in PAGES[page]["collections"]:
        rows = _rows(site, collection, [])
        assert (rows in (401, 403)) is private, (collection, rows)
    assert new["viewer"] == ""


@pytest.mark.parametrize("page", list(PAGES))
def test_row_actions_offered_are_the_same_and_the_engine_decides_them(world, page):
    site = world(page)
    owners = {
        "payments": {"pay-alice": "alice", "pay-bob": "bob"},
        "calendar": {"ev-alice": "alice", "ev-bob": "bob"},
        "forum": {"top-alice": "alice", "top-bob": "bob", "cat-alice": "alice", "cat-bob": "bob"},
    }[page]
    for who in VIEWERS:
        new = _new_facts(site, page, site.viewers[who])
        old = _old_facts(_render_old(page, new["viewer"] or None))
        if old["gated"]:
            continue
        for old_list, new_list in zip(old["lists"], new["lists"]):
            # The generator's own rule (list.py isMine): both ids present and equal,
            # and only if the list was handed the viewer at all.
            def offered(facts, lst):
                viewer = facts["viewer"] if lst["owner"] else ""
                return _offered_actions(owners, owners, viewer)
            assert offered(old, old_list) == offered(new, new_list), (who, old_list["collection"])
            # The calendar never offered row actions (it passes no owner), and still doesn't.
            if page == "calendar":
                assert offered(new, new_list) == []


# -- permission refusals: the engine's verdicts, unchanged by deleting the pages ---

def test_payments_other_users_cannot_touch_an_owners_payment_and_nobody_deletes_one(world):
    site = world("payments")
    alice, bob, anon = site.viewers["alice"], site.viewers["bob"], []
    path = "/collections/payments/records/pay-alice"
    assert site.call(path, headers=bob).status in (403, 404)
    assert site.call(path, headers=anon).status in (401, 403, 404)
    assert site.call(path, method="PUT", payload={"notes": "x"}, headers=bob).status in (403, 404)
    # Both generators offer the owner a delete button; the engine refuses it (a
    # recorded payment is never deleted), exactly as before the page went.
    assert site.call(path, method="DELETE", headers=alice).status in (403, 405)
    assert site.row("payments", "pay-alice")["id"] == "pay-alice"


def test_calendar_a_visitor_cannot_add_an_event_and_a_user_cannot_add_one_as_someone_else(world):
    site = world("calendar")
    record = {"id": "ev-new", "title": "t", "starts_at": "2026-12-02T10:00:00", "purpose": "meeting"}
    assert site.call("/collections/events/records", method="POST",
                     payload=dict(record, owner_id="alice"), headers=[]).status in (401, 403)
    # The old quick-add posted owner_id from the page; the form does the same. The
    # engine is the gate for both.
    forged = site.call("/collections/events/records", method="POST",
                       payload=dict(record, id="ev-forged", owner_id="alice"), headers=site.viewers["bob"])
    assert forged.status in (400, 403, 404, 409, 422), forged.status
    assert not [r for r in site.rows("events") if r["id"] == "ev-forged" and r["owner_id"] == "alice"]
    own = site.call("/collections/events/records", method="POST",
                    payload=dict(record, id="ev-own", owner_id="bob"), headers=site.viewers["bob"])
    assert own.status in (200, 201), (own.status, _text(own)[:200])


def test_forum_visitors_read_everything_but_write_nothing_and_users_edit_only_their_own(world):
    site = world("forum")
    assert site.call("/collections/forum_topics/records/top-alice", headers=[]).status == 200
    for collection, rec in (("forum_topics", {"id": "t-new", "category_id": "cat-alice", "title": "t",
                                               "content": "c", "owner_id": "x"}),
                            ("forum_categories", {"id": "c-new", "name": "n", "slug": "n", "owner_id": "x"})):
        # The view shows a visitor the Add button; the engine refuses what it posts.
        assert site.call(f"/collections/{collection}/records", method="POST",
                         payload=rec, headers=[]).status in (401, 403)
    bob = site.viewers["bob"]
    assert site.call("/collections/forum_topics/records/top-alice", method="PUT",
                     payload={"title": "hijack"}, headers=bob).status in (403, 404)
    assert site.call("/collections/forum_topics/records/top-alice", method="DELETE",
                     headers=bob).status in (403, 404)
    assert site.row("forum_topics", "top-alice")["title"] == "alice topic"
    own = site.call("/collections/forum_topics/records/top-bob", method="PUT",
                    payload={"title": "mine"}, headers=bob)
    assert own.status == 200, (own.status, _text(own)[:200])


# =============================================================================
# the conversion itself
# =============================================================================

@pytest.mark.parametrize("page", list(PAGES))
def test_the_page_object_is_gone_and_its_grant_is_retracted(world, page):
    spec = PAGES[page]
    site = world(page)
    object_id = "site_" + ("forum" if page == "forum" else page)
    manifest = json.loads((ROOT / "packages" / spec["package"] / "dbbasic-package.json").read_text())
    assert object_id not in {o["id"] for o in manifest["objects"]}
    assert not (ROOT / spec["old"]).exists()
    rules = json.loads((ROOT / "packages" / spec["package"] / "permissions" / "rules.json").read_text())
    assert object_id not in {r.get("object_id") for r in rules["rules"]}
    assert object_id in {r.get("object_id") for r in rules.get("retracted", [])}
    # Nothing answers at the old object id, even for an admin.
    assert site.call(f"/objects/{object_id}", headers=site.admin).status == 404
    # And nothing may be created there later by the leftover grant.
    for who in ([], site.viewers["alice"]):
        assert site.call(f"/objects/{object_id}", headers=who).status in (401, 403, 404)


@pytest.mark.parametrize("page", list(PAGES))
def test_the_view_is_public_but_only_an_admin_can_change_it(world, page):
    site = world(page)
    view_id = PAGES[page]["view"]
    path = f"/collections/views/records/{view_id}"
    for who in VIEWERS:
        assert site.call(path, headers=site.viewers[who]).status == 200, who
    for who in ("alice", "bob", "anonymous"):
        refused = site.call(path, method="PUT", payload={"blocks": "[]"}, headers=site.viewers[who])
        assert refused.status in (401, 403, 404), (who, refused.status)
        assert site.call(path, method="DELETE", headers=site.viewers[who]).status in (401, 403, 404)


def test_every_option_the_seeded_blocks_use_is_one_the_renderer_reads():
    """An unread key in a block is silently ignored: the page would render
    without the search box or the owner's row actions and nothing would say so."""
    renderer = (ROOT / "packages/app-views/objects/site/view_render.py").read_text()
    read = set(re.findall(r"block\.(\w+)", renderer))
    for page, spec in PAGES.items():
        seed = ROOT / "packages" / spec["package"] / "seed" / "views.tsv"
        import csv
        with open(seed, newline="") as handle:
            rows = [r for r in csv.DictReader(handle, delimiter="\t") if r["id"] == spec["view"]]
        assert len(rows) == 1, page
        for block in json.loads(rows[0]["blocks"]):
            assert set(block) - {"kind"} <= read, (page, set(block) - read)


def test_forum_pinned_solved_and_views_stay_visible_as_columns():
    """The old topic row folded `pinned . solved . N views` into a subtitle. The
    view has no subtitle composition, so the schema says table and the three
    facts are columns -- losing none of them."""
    schema = json.loads((ROOT / "packages/app-forum/schemas/forum_topics.json").read_text())
    assert schema["views"]["list_mode"] == "table"
    assert {"is_pinned", "is_solved", "views", "title"} <= set(schema["views"]["list_fields"])
    old = _old_source("forum")
    assert all(fact in old for fact in ("r.is_pinned", "r.is_solved", "r.views"))
