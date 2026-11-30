"""Stage-6 retrofit of packages/app-orders: the bespoke site_order_view.py
page is replaced by a seeded 59 detail view composed of three GENERIC block
renderers -- an editable+deletable `detail` block (the order; money renders
via /form's cents formatting, no custom JS, and status transitions become
status-field edits in the owner's edit form, guarded by the schema's own
10-flow transitions -- not one-click buttons, the same make-it-basic trade
app-forum's pin/lock takes), a `related` block (order_lines flat by
order_id -- order_lines stays a RELATIONAL collection, not embedded, so a
line remains individually addressable), and a `form` block with a FK
locked to the page's order (Add Line). Owner-only throughout: the
row-filtered collection API only ever returns real data to the order's
owner, same as the page it replaces.
"""

import json
from pathlib import Path

import object_packages
import object_permissions

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"
APP_ORDERS_DIR = PACKAGES_ROOT / "app-orders"


def _seed_rows(name):
    import csv

    with open(APP_ORDERS_DIR / "seed" / f"{name}.tsv", newline="") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def test_manifest_drops_bespoke_order_view_page_and_seeds_the_detail_view():
    package = object_packages.get_package("app-orders", root=PACKAGES_ROOT)
    # 0.3.0 deletes the bespoke /orders list page object too -- see
    # tests/test_app_orders_package.py.
    assert {obj["id"] for obj in package["objects"]} == {
        "system_order_totals",
        # 0.4.0: the pick queue as a number, for the attention band.
        "system_order_attention",
        # 0.5.0: the store-voice slice -- token minting, the public
        # /orders/track/{token} page, and the three customer emails.
        "system_order_portal_link",
        "system_order_email",
        "site_order_status",
        # 0.6.0: the drop-ship slice -- the action that raises the
        # vendor's purchase order from a sale order, and the two-row
        # margin read that proved margin needed no stored field.
        "action_dropship_order",
        "site_dropship_margin",
        # 0.13.0: the locked check that makes an online order's line a
        # hold on the shelf (order_lines.json `stock_hold`).
        "system_stock_hold",
        # 0.15.0: the locked check that freezes a billed or paid line
        # (order_lines.json `settled_line`).
        "system_line_freeze",
    }
    assert {entry["collection"] for entry in package["seed"]} == {
        "orders", "order_lines", "views", "site_routes",
    }
    assert {dep["id"] for dep in package["dependencies"]} == {"app-views"}


def test_order_view_object_file_is_deleted():
    assert not (APP_ORDERS_DIR / "objects" / "site" / "order_view.py").exists()


def test_order_view_composes_detail_related_and_fk_locked_form():
    rows = _seed_rows("views")
    # 0.3.0 added the /orders index view alongside this detail view, so
    # assert on the detail row rather than a total that keeps growing.
    rows = [r for r in rows if r["id"] == "view_order_detail"]
    assert len(rows) == 1
    view = rows[0]
    assert view["id"] == "view_order_detail"
    assert view["route"] == "/orders/{order_id}"
    blocks = json.loads(view["blocks"])
    kinds = [b["kind"] for b in blocks]
    assert kinds == ["detail", "related", "form"]

    detail, related, form = blocks

    # 1. editable+deletable order detail
    assert detail["collection"] == "orders"
    assert detail["record_id"] == "$record_id"
    assert detail["editable"] is True and detail["deletable"] is True
    assert detail["delete_redirect"] == "/orders"

    # 2. FLAT order_lines (a plain related list by order_id -- relational,
    # not embedded, so a line stays individually addressable)
    assert related["collection"] == "order_lines"
    assert related["fk_field"] == "order_id"
    assert related["match"] == "$record_id"
    assert related["title"] == "Line Items"

    # 3. add-line form with order_id locked to the page's order
    assert form["collection"] == "order_lines"
    assert form["fixed"] == {"order_id": "$record_id"}
    assert form["title"] == "Add Line"


def test_permalink_route_points_to_view_render():
    rows = _seed_rows("site_routes")
    # 0.3.0 appended the /orders index route, so assert on the detail row
    # rather than a total that keeps growing.
    rows = [r for r in rows if r["id"] == "route_order_detail"]
    assert len(rows) == 1
    assert rows[0]["pattern"] == "/orders/{order_id}"
    assert rows[0]["object_id"] == "site_view_render"


def test_permissions_no_longer_reference_the_removed_object():
    payload = json.loads((APP_ORDERS_DIR / "permissions" / "rules.json").read_text())
    object_ids = {rule.get("object_id") for rule in payload["rules"]}
    assert "site_order_view" not in object_ids
    # The /orders list page is a seeded view rendered by site_view_render;
    # the old site_orders grant named an object nothing ships, so it made
    # any object later created under that id public (bug-reports/
    # 2026-11-28-06-14-43). It is gone too.
    assert "site_orders" not in object_ids


def test_no_public_read_survives_the_retrofit():
    """Orders and order_lines stay owner-private: the retrofit must not
    have added a public read rule on either collection, and the removed
    object's public-execute rule must be gone too (already covered
    above)."""
    payload = json.loads((APP_ORDERS_DIR / "permissions" / "rules.json").read_text())
    policy = object_permissions.policy_from_dict(
        {"access_mode": "role_based", "rules": payload["rules"]}
    )
    for collection in ("orders", "order_lines"):
        decision = object_permissions.check_permission(
            None, object_permissions.READ, policy=policy, collection=collection,
            record={"owner_id": "7"},
        )
        assert decision.allowed is False, f"anonymous read should be denied on {collection}"


def test_dry_run_is_safe(tmp_path):
    object_root = tmp_path / "objects"
    object_root.mkdir()
    plan = object_packages.dry_run_package(
        "app-orders", root=PACKAGES_ROOT, base_dir=tmp_path / "data", object_roots=[object_root],
    )
    assert plan["safe_to_install"] is True
    assert plan["warnings"] == []
