"""The worked recipes in docs/package-authoring.md run, and answer what the page says.

The page builds a small `deals` package from JSON blocks marked
`<!-- recipe: NAME -->` and then says what each recipe returns for ann, bob and
carol. A recipe nobody ran is a recipe that rots, and these were written
because a trial of the docs found people guessing. This test builds the package
from those exact blocks (not from copies of them here), applies each recipe and
checks the table the page prints: if a block stops working, or a stated answer
stops being true, this fails and the page gets fixed with it.
"""

import json
import re
import shutil
from pathlib import Path

import pytest

import object_packages
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs" / "package-authoring.md").read_text(encoding="utf-8")
BLOCK = re.compile(r"<!-- recipe: ([a-z-]+) -->\n```json\n(.*?)\n```", re.DOTALL)
RECIPES = {name: json.loads(body) for name, body in BLOCK.findall(DOC)}
PYTHON_BLOCK = re.compile(r"<!-- recipe: ([a-z-]+) -->\n```python\n(.*?)\n```", re.DOTALL)
PYTHON_RECIPES = dict(PYTHON_BLOCK.findall(DOC))

RECORDS = "/collections/deals/records"


def test_every_recipe_block_the_page_promises_is_there():
    assert set(RECIPES) == {
        "deals-manifest", "deals-schema", "deals-rules", "deals-auditor-rule",
        "deals-attention", "deals-assignee-rule", "deals-locked-when",
        "deals-nav", "deals-close-date-manifest", "deals-close-date-field",
        "deals-close-date-checks", "deals-follow-up-field", "deals-follow-up-check-entry",
        "deals-type-schema", "deals-type-manifest", "deals-type-rule", "deals-type-fields",
        "deals-type-keys",
    }
    assert set(PYTHON_RECIPES) == {"deals-close-check", "deals-follow-up-check", "upgrade-test",
                                   "deals-type-hook"}


def test_the_upgrade_test_recipe_runs_as_printed(tmp_path, monkeypatch):
    """The page tells a newcomer to save this block as a pytest file and run it
    from the repository root: run it exactly so."""
    monkeypatch.chdir(ROOT)
    namespace = {}
    exec(compile(PYTHON_RECIPES["upgrade-test"], "upgrade-test", "exec"), namespace)
    namespace["test_the_upgrade_keeps_old_rows_and_gives_new_rows_the_default"](tmp_path)


def test_a_fragment_says_where_it_goes():
    """The page promises that each fragment's sentence names its file and place."""
    assert "**Append this object to the `rules` array** in `permissions/rules.json`" in DOC
    assert "**Merge both keys into the top level of `dbbasic-package.json`**" in DOC
    assert "**Merge that key into the top level of `schemas/deals.json`**" in DOC
    assert "**1. `dbbasic-package.json`**" in DOC and "**2. `schemas/deals.json`**" in DOC


def build(tmp_path, *, auditor=False, attention=False, locked=False, nav=False, close_check=False,
          follow_up=False):
    """The deals package as the page assembles it, with the chosen recipes applied."""
    root = tmp_path / "packages"
    shutil.copytree(ROOT / "packages" / "app-nav", root / "app-nav")
    package = root / "deals"
    (package / "schemas").mkdir(parents=True)
    (package / "permissions").mkdir()
    manifest = dict(RECIPES["deals-manifest"])
    schema = json.loads(json.dumps(RECIPES["deals-schema"]))
    rules = json.loads(json.dumps(RECIPES["deals-rules"]))
    if auditor:
        rules["rules"].append(RECIPES["deals-auditor-rule"])
    if attention:
        manifest.update(RECIPES["deals-attention"])
        rules["rules"].append(RECIPES["deals-assignee-rule"])
    if locked:
        schema.update(RECIPES["deals-locked-when"])
    if nav:
        manifest.update(RECIPES["deals-nav"])
        for entry in manifest["attention"]:
            entry["nav_id"] = "deals"           # the page says: add this to both entries
    if close_check or follow_up:
        manifest.update(RECIPES["deals-close-date-manifest"])              # merge into the top level
        schema["fields"].append(RECIPES["deals-close-date-field"])         # append to `fields`
        schema.update(json.loads(json.dumps(RECIPES["deals-close-date-checks"])))   # merge into the top level
        source = PYTHON_RECIPES["deals-close-check"]
        if follow_up:
            schema["fields"].append(RECIPES["deals-follow-up-field"])
            schema["locked_checks"].append(RECIPES["deals-follow-up-check-entry"])
            source += "\n\n" + PYTHON_RECIPES["deals-follow-up-check"]
        (package / "objects" / "hook").mkdir(parents=True)
        (package / "objects" / "hook" / "deals.py").write_text(source + "\n")
    (package / "dbbasic-package.json").write_text(json.dumps(manifest))
    (package / "schemas" / "deals.json").write_text(json.dumps(schema))
    (package / "permissions" / "rules.json").write_text(json.dumps(rules))
    return root


def create(box, who, title, **more):
    status, body = box.call(who, "POST", RECORDS, {"title": title, "owner_id": who, **more})
    assert status == 201, body
    return body["record"]["id"]


def test_the_base_package_lets_each_person_see_only_their_own_deals(tmp_path):
    with Sandbox(["deals"], packages_dir=build(tmp_path)) as box:
        box.add_user("ann")
        box.add_user("bob")
        create(box, "ann", "Ann one")
        assert box.call("ann", "GET", RECORDS)[1]["total"] == 1
        assert box.call("bob", "GET", RECORDS)[1]["total"] == 0


def test_recipe_a_a_role_reads_every_row_while_only_owners_write(tmp_path):
    with Sandbox(["deals"], packages_dir=build(tmp_path, auditor=True)) as box:
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("carol", roles=["auditor"])
        ann_one = create(box, "ann", "Ann one")
        create(box, "ann", "Ann two")
        create(box, "bob", "Bob one")

        assert box.call("ann", "GET", RECORDS)[1]["total"] == 2
        assert box.call("bob", "GET", RECORDS)[1]["total"] == 1
        status, body = box.call("carol", "GET", RECORDS)
        assert (status, body["total"]) == (200, 3)

        status, body = box.call("carol", "GET", RECORDS + "?limit=2&offset=2")
        assert (status, body["count"], body["total"], body["has_more"]) == (200, 1, 3, False)
        status, body = box.call("carol", "GET", RECORDS + "?owner_id=ann")
        assert (status, body["total"]) == (200, 2)
        status, body = box.call("carol", "GET", "/api/search?q=Ann&collections=deals")
        assert status == 200 and len(body["results"]["deals"]) == 2

        for who, method, payload in (("carol", "PUT", {"title": "x"}), ("carol", "DELETE", None),
                                     ("bob", "PUT", {"title": "x"})):
            status, body = box.call(who, method, f"{RECORDS}/{ann_one}", payload)
            action = {"PUT": "update", "DELETE": "delete"}[method]
            assert (status, body["error"]) == (
                403, f"no matching role rule for {action} on collection deals"), (who, method)

        assert box.call("ann", "POST", RECORDS, {"title": "x", "owner_id": "ann"})[0] == 201
        # Left out, owner_id is the caller's (stamped before the rule is asked).
        status, body = box.call("ann", "POST", RECORDS, {"title": "x"})
        assert (status, body["record"]["owner_id"]) == (201, "ann")
        assert box.call("ann", "POST", RECORDS, {"title": "x", "owner_id": "bob"})[0] == 403


def attention_for(box, who):
    status, body = box.call(who, "GET", "/objects/action_nav_entries")
    assert status == 200, body
    return {row["id"]: row["count"] for row in body["attention"]}


def test_recipe_b_a_count_over_rows_i_own_or_am_assigned_is_two_entries(tmp_path):
    with Sandbox(["deals"], packages_dir=build(tmp_path, attention=True)) as box:
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("carol", roles=["auditor"])
        create(box, "ann", "Ann one", assigned_to="bob")
        create(box, "ann", "Ann two", assigned_to="bob")
        create(box, "bob", "Bob one")

        assert attention_for(box, "ann") == {"deals_i_own": 2}
        assert attention_for(box, "bob") == {"deals_assigned_to_me": 2, "deals_i_own": 1}
        assert attention_for(box, "carol") == {}        # both queues are 0, and a zero is never shown


def test_recipe_b_a_deal_owned_and_assigned_to_the_same_person_counts_once(tmp_path):
    with Sandbox(["deals"], packages_dir=build(tmp_path, attention=True)) as box:
        box.add_user("ann")
        box.add_user("bob")
        create(box, "bob", "Bob to himself", assigned_to="bob")
        create(box, "ann", "Ann to bob", assigned_to="bob")
        create(box, "bob", "Bob unassigned")
        assert attention_for(box, "bob") == {"deals_assigned_to_me": 1, "deals_i_own": 2}   # 3 deals, 3 counted
        assert attention_for(box, "ann") == {"deals_i_own": 1}


def test_recipe_b_without_the_assignee_read_rule_the_assignee_sees_zero(tmp_path):
    """The page says the second queue needs its own read grant. Prove the
    sentence by taking the grant away."""
    root = build(tmp_path, attention=True)
    rules_path = root / "deals" / "permissions" / "rules.json"
    rules = json.loads(rules_path.read_text())
    rules["rules"] = [rule for rule in rules["rules"] if "assigned_to" not in rule.get("row_filter", {})]
    rules_path.write_text(json.dumps(rules))
    with Sandbox(["deals"], packages_dir=root) as box:
        box.add_user("ann")
        box.add_user("bob")
        create(box, "ann", "Ann one", assigned_to="bob")
        assert attention_for(box, "bob") == {}


def test_recipe_c_freeze_some_fields_once_settled(tmp_path):
    with Sandbox(["deals"], packages_dir=build(tmp_path, locked=True)) as box:
        box.add_user("ann")
        deal = create(box, "ann", "Ann one", description="d", amount_cents="500")
        path = f"{RECORDS}/{deal}"
        assert box.call("ann", "PUT", path, {"title": "Ann 1"})[0] == 200        # open: nothing is frozen
        assert box.call("ann", "PUT", path, {"status": "won"})[0] == 200

        status, body = box.call("ann", "PUT", path, {"assigned_to": "carol"})
        assert status == 200                                                     # not a frozen field
        status, body = box.call("ann", "PUT", path, {"title": "late"})
        assert (status, body["code"], body["fields"]) == (409, "record_locked", ["title"])
        assert body["error"].startswith("A settled deal's")
        assert box.call("ann", "PUT", path, {"title": "Ann 1"})[0] == 200        # unchanged is not a change
        status, body = box.call("ann", "DELETE", path)
        assert (status, body["code"], body["fields"]) == (409, "record_locked", [])
        assert box.call("admin", "PUT", path, {"title": "admin"})[0] == 409      # nobody is exempt
        status, body = box.call("ann", "PUT", path, {"status": "open"})
        assert status == 400 and "cannot move from 'won' to 'open' (allowed: none)" in body["error"]


def test_recipe_c_a_field_added_later_is_free_under_fields_and_frozen_under_except(tmp_path):
    root = build(tmp_path, locked=True)
    schema_path = root / "deals" / "schemas" / "deals.json"
    schema = json.loads(schema_path.read_text())
    schema["fields"].append({"name": "region", "type": "text"})
    schema["locked_when"][0]["fields"] = ["title"]
    schema_path.write_text(json.dumps(schema))
    with Sandbox(["deals"], packages_dir=root) as box:
        box.add_user("ann")
        deal = create(box, "ann", "x")
        box.call("ann", "PUT", f"{RECORDS}/{deal}", {"status": "won"})
        assert box.call("ann", "PUT", f"{RECORDS}/{deal}", {"region": "emea"})[0] == 200

    schema["locked_when"] = [{"when": {"status": ["won", "lost"]}, "except": ["assigned_to"]}]
    schema_path.write_text(json.dumps(schema))
    with Sandbox(["deals"], packages_dir=root) as box:
        box.add_user("ann")
        deal = create(box, "ann", "x")
        box.call("ann", "PUT", f"{RECORDS}/{deal}", {"status": "won"})
        status, body = box.call("ann", "PUT", f"{RECORDS}/{deal}", {"region": "emea"})
        assert (status, body["fields"]) == (409, ["region"])


def test_recipe_d_add_a_field_and_show_it_in_the_list(tmp_path):
    root = build(tmp_path)
    with Sandbox(["deals"], packages_dir=root) as box:
        box.add_user("ann")
        old = create(box, "ann", "old")

        schema_path = root / "deals" / "schemas" / "deals.json"
        schema = json.loads(schema_path.read_text())
        schema["fields"].append({"name": "priority", "type": "enum", "enum": ["low", "normal", "high"],
                                 "default": "normal", "label": "Priority"})
        schema["forms"]["default"]["fields"].append("priority")
        schema["views"]["list_fields"].append("priority")
        schema["version"] = 2
        schema_path.write_text(json.dumps(schema))

        with pytest.raises(object_packages.PackageInstallError, match="allow_replace"):
            object_packages.install_package("deals", root=root, base_dir=box.data_dir,
                                            object_roots=[box.objects_dir])
        result = object_packages.install_package("deals", root=root, base_dir=box.data_dir,
                                                 object_roots=[box.objects_dir], allow_replace=True)
        assert [(s["collection"], s["status"]) for s in result["schemas"]] == [("deals", "updated")]

        status, body = box.call("ann", "GET", "/api/schema/deals")
        names = [field["name"] for field in body["schema"]["fields"]]
        assert "priority" in names and "priority" in body["schema"]["views"]["list_fields"]
        assert "priority" in body["schema"]["forms"]["default"]["fields"]
        assert "version" not in body["schema"]                                   # the public view omits it
        assert box.call("admin", "GET", "/schemas/deals")[1]["schema"]["version"] == 2

        new = create(box, "ann", "new")
        assert box.call("ann", "GET", f"{RECORDS}/{new}")[1]["record"]["priority"] == "normal"
        assert not box.call("ann", "GET", f"{RECORDS}/{old}")[1]["record"].get("priority")   # no backfill
        status, body = box.call("ann", "GET", RECORDS + "?priority=normal")
        assert [row["title"] for row in body["records"]] == ["new"]
        status, body = box.call("ann", "POST", RECORDS, {"title": "x", "owner_id": "ann", "priority": "urgent"})
        assert (status, body["error"]) == (400, "Record field 'priority' must be one of: low, normal, high")


def doc_text_blocks():
    return re.findall(r"```text\n(.*?)\n```", DOC, re.DOTALL)


def test_the_seeded_view_and_route_examples_install_and_serve(tmp_path, monkeypatch):
    """The "Seeded Views And Site Routes" section prints a views.tsv and a
    site_routes.tsv for `deals`. They must pass the DRON checks, merge in on
    install, and answer at their URLs once site routes are on."""
    import csv
    import io

    from test_dron_schema import ROUTE_COLUMNS, _view_row_problems

    routes_tsv, views_tsv = [b for b in doc_text_blocks() if b.startswith(("id\tpattern", "id\ttitle"))]
    assert routes_tsv.startswith("id\tpattern") and views_tsv.startswith("id\ttitle")
    views = list(csv.DictReader(io.StringIO(views_tsv), delimiter="\t"))
    routes = list(csv.DictReader(io.StringIO(routes_tsv), delimiter="\t"))
    assert [v["id"] for v in views] == ["view_deals", "view_deals_detail"]
    for row in views:
        assert not _view_row_problems(row), row["id"]
    for row in routes:
        assert set(row) <= ROUTE_COLUMNS
    assert {r["pattern"] for r in routes} == {v["route"] for v in views}   # the pairing the page demands

    root = build(tmp_path)
    shutil.copytree(ROOT / "packages" / "app-views", root / "app-views")
    package = root / "deals"
    (package / "seed").mkdir()
    (package / "seed" / "views.tsv").write_text(views_tsv + "\n")
    (package / "seed" / "site_routes.tsv").write_text(routes_tsv + "\n")
    manifest = json.loads((package / "dbbasic-package.json").read_text())
    manifest["dependencies"] = ["app-views"]
    manifest["seed"] = [{"collection": "views", "path": "seed/views.tsv"},
                        {"collection": "site_routes", "path": "seed/site_routes.tsv"}]
    (package / "dbbasic-package.json").write_text(json.dumps(manifest))

    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    with Sandbox(["deals"], packages_dir=root) as box:
        assert box.installed == ["app-views", "deals"]
        box.add_user("ann")
        assert box.call("admin", "GET", "/collections/views/records")[1]["total"] == 2
        route_ids = {r["id"] for r in box.call("admin", "GET", "/collections/site_routes/records")[1]["records"]}
        assert {"route_deals", "route_deals_detail"} <= route_ids   # beside the two app-views ships
        status, body = box.call("ann", "GET", "/deals")
        assert status == 200 and "const VIEW_ID = 'view_deals';" in body
        status, body = box.call("ann", "GET", "/deals/some-deal-id")
        assert status == 200 and "const VIEW_ID = 'view_deals_detail';" in body
        assert "RECORD_ID = 'some-deal-id'" in body


def test_recipe_b_two_queues_on_one_nav_entry_are_summed_into_its_badge(tmp_path):
    """The page says a door's badge is the total of every queue naming it."""
    with Sandbox(["deals"], packages_dir=build(tmp_path, attention=True, nav=True)) as box:
        box.add_user("ann")
        box.add_user("bob")
        create(box, "ann", "Ann one", assigned_to="bob")
        create(box, "ann", "Ann two", assigned_to="bob")
        create(box, "bob", "Bob one")
        for who, expected in (("ann", 2), ("bob", 3)):
            status, body = box.call(who, "GET", "/objects/action_nav_entries")
            door = {entry["id"]: entry for entry in body["entries"]}["deals"]
            assert (status, door["count"]) == (200, expected), who


def test_recipe_e_a_check_can_read_the_record_and_the_clock(tmp_path):
    from datetime import date, timedelta
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    with Sandbox(["deals"], packages_dir=build(tmp_path, close_check=True)) as box:
        box.add_user("ann")
        status, body = box.call("ann", "POST", RECORDS,
                                {"title": "late", "owner_id": "ann", "close_on": yesterday})
        assert (status, body["code"], body["check"]) == (409, "check_refused", "close_date")
        assert body["error"] == "A deal cannot close in the past."
        deal = create(box, "ann", "ok", close_on=tomorrow)
        assert box.call("ann", "PUT", f"{RECORDS}/{deal}", {"title": "renamed"})[0] == 200
        status, body = box.call("ann", "PUT", f"{RECORDS}/{deal}", {"close_on": yesterday})
        assert (status, body["code"]) == (409, "check_refused")
        assert box.call("ann", "PUT", f"{RECORDS}/{deal}", {"close_on": tomorrow})[0] == 200
        assert box.call("ann", "POST", RECORDS, {"title": "none", "owner_id": "ann"})[0] == 201


def test_recipe_e_a_datetime_check_compares_aware_and_naive_values_in_utc(tmp_path):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    past, future = now - timedelta(hours=1), now + timedelta(hours=1)
    fmt = "%Y-%m-%dT%H:%M:%S"
    with Sandbox(["deals"], packages_dir=build(tmp_path, follow_up=True)) as box:
        box.add_user("ann")
        for sent in (future.strftime(fmt) + "Z",                                   # what the form sends
                     future.strftime(fmt),                                         # naive: read as UTC
                     future.astimezone(timezone(timedelta(hours=2))).isoformat(),  # aware, +02:00
                     future.isoformat().replace("+00:00", "Z")):                   # microseconds, Z
            status, body = box.call("ann", "POST", RECORDS,
                                    {"title": "ok", "owner_id": "ann", "follow_up_at": sent})
            assert status == 201, (sent, body)
        for sent in (past.strftime(fmt) + "Z", past.strftime(fmt),
                     past.astimezone(timezone(timedelta(hours=-5))).isoformat()):
            status, body = box.call("ann", "POST", RECORDS,
                                    {"title": "late", "owner_id": "ann", "follow_up_at": sent})
            assert (status, body["code"], body["check"]) == (409, "check_refused", "follow_up"), sent
        assert box.call("ann", "POST", RECORDS, {"title": "x", "owner_id": "ann"})[0] == 201   # optional
        assert box.call("ann", "POST", RECORDS,
                        {"title": "x", "owner_id": "ann", "follow_up_at": "soon"})[0] == 400   # the platform's own check


def test_recipe_e_a_stored_value_the_check_cannot_read_raises_so_the_write_fails_closed(tmp_path):
    """The write validator keeps unparseable text out of the API, so an old row or an
    import is how one reaches a check. The recipe lets the ValueError out; the platform
    answers any exception from a check with 503 check_unavailable (tests/test_locked_checks.py,
    the RAISES case)."""
    root = build(tmp_path, follow_up=True)
    hook = root / "deals" / "objects" / "hook" / "deals.py"
    namespace = {}
    exec(compile(hook.read_text(), str(hook), "exec"), namespace)
    with pytest.raises(ValueError):
        namespace["FOLLOW_UP_CHECK"]({"record": {"follow_up_at": "garbage"}})
    assert namespace["FOLLOW_UP_CHECK"]({"record": {"follow_up_at": ""}}) is None


def test_unique_is_case_sensitive_by_default_and_trims_edges_only(tmp_path):
    """The page states this; ignore_case is the opt-in."""
    for ignore_case in (False, True):
        root = build(tmp_path / str(ignore_case))
        path = root / "deals" / "schemas" / "deals.json"
        schema = json.loads(path.read_text())
        schema["unique"] = [{"fields": ["title"], **({"ignore_case": True} if ignore_case else {})}]
        path.write_text(json.dumps(schema))
        with Sandbox(["deals"], packages_dir=root) as box:
            box.add_user("ann")
            create(box, "ann", "Acme")
            assert box.call("ann", "POST", RECORDS, {"title": "Acme ", "owner_id": "ann"})[0] == 409   # trimmed
            assert box.call("ann", "POST", RECORDS, {"title": " Acme", "owner_id": "ann"})[0] == 409
            assert box.call("ann", "POST", RECORDS, {"title": "Ac me", "owner_id": "ann"})[0] == 201   # inner space counts
            lower = box.call("ann", "POST", RECORDS, {"title": "acme", "owner_id": "ann"})
            assert lower[0] == (409 if ignore_case else 201)


def test_a_required_field_must_be_in_every_create_payload_of_a_real_package():
    """The page tells a newcomer to send `first_name` when creating a contact."""
    with Sandbox(["app-contacts"]) as box:
        box.add_user("ann")
        path = "/collections/contacts/records"
        status, body = box.call("ann", "POST", path, {"last_name": "Lee", "owner_id": "ann"})
        assert (status, body["error"]) == (400, "Record field 'first_name' is required")
        assert box.call("ann", "POST", path, {"first_name": "Ada", "owner_id": "ann"})[0] == 201


def test_integers_and_booleans_come_back_as_strings_and_the_schema_says_which(tmp_path):
    """The page says what a client should expect on the wire; this is the claim."""
    with Sandbox(["deals"], packages_dir=build(tmp_path)) as box:
        box.add_user("ann")
        deal = create(box, "ann", "x", amount_cents=500)           # a JSON number goes in
        record = box.call("ann", "GET", f"{RECORDS}/{deal}")[1]["record"]
        assert record["amount_cents"] == "500"                     # a string comes out
        assert box.call("ann", "GET", RECORDS + "?amount_cents=500")[1]["total"] == 1
        assert box.call("ann", "POST", RECORDS, {"title": "x", "owner_id": "ann",
                                                 "amount_cents": "5.5"})[0] == 400
        types = {f["name"]: f["type"] for f in box.call("ann", "GET", "/api/schema/deals")[1]["schema"]["fields"]}
        assert types["amount_cents"] == "integer"
    with Sandbox(["app-views", "app-notes"]) as box:
        box.add_user("ann")
        for sent in (True, "true", "yes", 1):
            status, body = box.call("ann", "POST", "/collections/notes/records",
                                    {"content": "n", "owner_id": "ann", "is_public": sent})
            assert body["record"]["is_public"] == "true", sent
        status, body = box.call("ann", "POST", "/collections/notes/records",
                                {"content": "n", "owner_id": "ann", "is_public": False})
        assert body["record"]["is_public"] == "false"


# --- A requirement another collection decides (deals-type-*) -----------------

def build_typed(tmp_path):
    """The base deals package with the six deal-type blocks applied as the
    page says: a new schema file, two manifest keys merged, a rule appended,
    three fields appended, two schema keys merged, a new hook file."""
    root = build(tmp_path)
    package = root / "deals"
    manifest = json.loads((package / "dbbasic-package.json").read_text())
    schema = json.loads((package / "schemas" / "deals.json").read_text())
    rules = json.loads((package / "permissions" / "rules.json").read_text())
    (package / "schemas" / "deal_types.json").write_text(json.dumps(RECIPES["deals-type-schema"]))
    manifest.update(RECIPES["deals-type-manifest"])
    rules["rules"].append(RECIPES["deals-type-rule"])
    schema["fields"].extend(RECIPES["deals-type-fields"])
    schema.update(json.loads(json.dumps(RECIPES["deals-type-keys"])))
    (package / "objects" / "hook").mkdir(parents=True)
    (package / "objects" / "hook" / "deal_po.py").write_text(PYTHON_RECIPES["deals-type-hook"] + "\n")
    (package / "dbbasic-package.json").write_text(json.dumps(manifest))
    (package / "schemas" / "deals.json").write_text(json.dumps(schema))
    (package / "permissions" / "rules.json").write_text(json.dumps(rules))
    return root


def test_recipe_f_a_requirement_another_collection_decides(tmp_path):
    import object_records

    with Sandbox(["deals"], packages_dir=build_typed(tmp_path)) as box:
        box.add_user("ann")
        status, body = box.call("admin", "POST", "/collections/deal_types/records",
                                {"name": "Enterprise", "requires_po": True})
        assert status == 201, body
        enterprise = body["record"]["id"]

        status, body = box.call("ann", "POST", RECORDS, {"title": "Big", "owner_id": "ann",
                                                         "deal_type_id": enterprise})
        assert (status, body["record"]["po_required"]) == (201, "true")
        big = body["record"]["id"]
        status, body = box.call("ann", "PUT", f"{RECORDS}/{big}", {"status": "won"})
        assert (status, body["error"]) == (
            400, "Record field 'po_number' is required when po_required is true and status is won")
        status, body = box.call("ann", "PUT", f"{RECORDS}/{big}", {"status": "won", "po_number": "PO-1"})
        assert status == 200, body

        plain = create(box, "ann", "Small")
        status, body = box.call("ann", "PUT", f"{RECORDS}/{plain}", {"status": "won"})
        assert (status, body["record"]["po_required"]) == (200, "false")

        with pytest.raises(object_records.CheckRefusedError, match="po_required must be true"):
            object_records.create_collection_record(
                "deals", {"title": "Import", "owner_id": "ann", "deal_type_id": enterprise,
                          "po_required": "false"},
                base_dir=box.data_dir, roots=[box.objects_dir])

        status, _ = box.call("admin", "PUT", f"/collections/deal_types/records/{enterprise}",
                             {"requires_po": False})
        assert status == 200
        assert box.call("ann", "GET", f"{RECORDS}/{big}")[1]["record"]["po_required"] == "true"
