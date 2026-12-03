"""Old provider vs declaration, same data, same viewer.

The attention providers below were deleted in favour of a `collection` +
`where` declaration (object_attention). The claim this file proves is that
nothing a person is shown changed except what the permission rules say
they may not see:

- the label, link, door, group and severity of every migrated queue are
  the ones the old manifest declared;
- for every viewer, the declared count and detail equal what the DELETED
  provider (loaded from the commit before its migration: 3e3240c for the
  first eight, b014147 for invoices, parcels and mailboxes) answers when
  it is shown only the rows that viewer may read. For an admin that is the
  provider's answer over everything, i.e. exactly the old number;
- the one intended difference, stated rather than hidden: the old number
  was computed with no viewer and shown to every signed-in user, so a
  member with no grant used to see the whole queue and now sees nothing.
  The providers that stay code keep their one number, now shown only to a
  viewer who may read every row it was folded from (the last test).

The data is the real packages' schemas and permission rules (installed,
not copied), with rows for an admin, a manager, two members and a
signed-in user who owns nothing.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_access
import object_attention
import object_packages
import object_records

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
# The commit before each migration: the first eight queues were declared
# after 3e3240c, the next three (which needed a threshold read from a
# setting and a fixed-sentence detail) after b014147.
FIRST, SECOND = "3e3240c", "b014147"

# attention id -> (package, deleted provider path, the commit it is read from)
MIGRATED = {
    "expenses_to_approve": ("app-finance", "objects/system/expense_attention.py", FIRST),
    "time_to_approve": ("app-timers", "objects/system/time_attention.py", FIRST),
    "backorders_waiting": ("app-catalog", "objects/system/backorder_attention.py", FIRST),
    "disputes_open": ("app-disputes", "objects/system/dispute_attention.py", FIRST),
    "scans_to_confirm": ("app-intake", "objects/system/scan_attention.py", FIRST),
    "returns_to_disposition": ("app-returns", "objects/system/return_attention.py", FIRST),
    "runs_needing_review": ("app-runner", "objects/system/review_attention.py", FIRST),
    "bank_lines_unmatched": ("app-banking", "objects/system/bank_attention.py", FIRST),
    "invoices_overdue": ("app-invoices", "objects/system/invoice_attention.py", SECOND),
    "shipments_stuck_in_transit": ("app-shipping", "objects/system/shipment_attention.py", SECOND),
    "mail_accounts_failing": ("app-mail-sync", "objects/system/mail_sync_attention.py", SECOND),
}

VIEWERS = {
    "admin": {"user_id": "ops", "roles": ["admin"]},
    "manager": {"user_id": "meg", "roles": ["manager"]},
    "ann": {"user_id": "ann"},
    "bob": {"user_id": "bob"},
    "nobody": {"user_id": "zed"},
}


def _git_show(before: str, path: str) -> str | None:
    try:
        return subprocess.run(["git", "show", f"{before}:{path}"], cwd=ROOT, check=True,
                              capture_output=True, text=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _old_provider(package: str, path: str, before: str):
    source = _git_show(before, f"packages/{package}/{path}")
    if source is None:
        pytest.skip(f"{before} is not in this checkout's history")
    spec = importlib.util.spec_from_loader(f"old_{package}_{Path(path).stem}", loader=None)
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, path, "exec"), module.__dict__)
    return module


def _old_manifest_entry(package: str, attention_id: str, before: str) -> dict:
    source = _git_show(before, f"packages/{package}/dbbasic-package.json")
    if source is None:
        pytest.skip(f"{before} is not in this checkout's history")
    manifest = json.loads(source)
    return next(entry for entry in manifest["attention"] if entry["id"] == attention_id)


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


def _ago(days=0, hours=0):
    return (datetime.now(timezone.utc) - timedelta(days=days, hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _day(days):
    return (date.today() - timedelta(days=days)).isoformat()


# Owners rotate through ann, bob and nobody-in-particular ("" -- an unowned
# row only an admin or a collection grant reaches).
OWNERS = ("ann", "bob", "", "ann")


def _rows():
    """{collection: [rows]}: waiting and not-waiting rows, every owner,
    dates either side of each threshold, and the hand-edited cells the old
    providers tolerated (an amount that will not parse, a blank date)."""
    out = {}
    out["expenses"] = [
        {"status": status, "amount_cents": amount, "description": "x", "incurred_on": _day(1)}
        for status, amount in (("submitted", "12345"), ("submitted", "99"),
                               ("submitted", "250000"), ("draft", "500"),
                               # 1, not 0: expenses now declare validation.min 1
                               ("approved", "700"), ("submitted", "1"))]
    out["time_logs"] = [
        {"status": status, "duration_seconds": seconds, "started_at": _ago(1)}
        for status, seconds in (("submitted", "5400"), ("submitted", "1800"),
                                ("draft", "3600"), ("submitted", "17"), ("billed", "60"))]
    out["backorders"] = [
        {"status": status, "requested_on": requested, "product_id": "p1", "kind": "backorder"}
        for status, requested in (("open", _day(21)), ("open", _day(0)), ("open", ""),
                                  ("filled", _day(40)), ("open", _day(3)))]
    out["disputes"] = [
        {"status": status, "created_at": created, "kind": "shipment", "summary": "s"}
        for status, created in (("open", _ago(15, 2)), ("open", _ago(0, 3)),
                                ("investigating", _ago(30)), ("open", _ago(4, 1)),
                                ("resolved", _ago(2)))]
    out["scans"] = [
        {"status": status, "created_at": created}
        for status, created in (("extracted", _ago(8)), ("extracted", _ago(6, 20)),
                                ("pending", _ago(30)), ("extracted", _ago(12)),
                                ("confirmed", _ago(9)))]
    out["shipments"] = [
        {"direction": direction, "status": status, "created_at": created, "order_id": "o1"}
        for direction, status, created in (
            ("inbound", "received", _ago(9)), ("inbound", "received", _ago(2)),
            ("outbound", "received", _ago(20)), ("inbound", "authorized", _ago(10)),
            ("inbound", "received", _ago(7, 2)))]
    # Parcels on the road, either side of the stuck threshold (the setting
    # below says 7; the provider's default was 10), one with no handover
    # date, one inbound and one merely shipped.
    out["shipments"] += [
        {"direction": direction, "status": status, "shipped_on": shipped, "order_id": "o1"}
        for direction, status, shipped in (
            ("outbound", "in_transit", _day(30)), ("outbound", "in_transit", _day(7)),
            ("outbound", "in_transit", _day(6)), ("outbound", "in_transit", ""),
            ("inbound", "in_transit", _day(20)), ("outbound", "shipped", _day(40)),
            ("outbound", "in_transit", _day(12)), ("outbound", "in_transit", _day(8)))]
    out["invoices"] = [
        {"doc_type": doc_type, "status": status, "due_date": due, "number": f"INV-{index}",
         "customer_name": "C"}
        for index, (doc_type, status, due) in enumerate((
            ("invoice", "sent", _day(10)), ("invoice", "overdue", _day(45)),
            ("invoice", "paid", _day(30)), ("invoice", "draft", _day(60)),
            ("quote", "sent", _day(20)), ("invoice", "partial", _day(1)),
            ("invoice", "sent", _day(0)), ("invoice", "sent", ""),
            ("credit_note", "sent", _day(5)), ("invoice", "void", _day(9)),
            ("invoice", "overdue", _day(3)), ("invoice", "sent", _day(-4))))]
    out["mail_accounts"] = [
        {"enabled": enabled, "sync_attempts": attempts, "email_address": f"m{index}@x.test",
         "host": "imap.x.test"}
        for index, (enabled, attempts) in enumerate((
            ("true", "3"), ("true", "7"), ("false", "4"), ("true", "2"),
            ("true", "0"), ("", "3"), ("true", "3"), ("false", "9")))]
    out["template_runs"] = [
        {"status": status, "price_cents": price, "template_id": "t1", "handler": "h"}
        for status, price in (("needs_review", "1250"), ("needs_review", "0"),
                              ("succeeded", "999"), ("needs_review", "100075"),
                              ("needs_review", ""))]
    out["bank_lines"] = [
        {"match_status": status, "posted_on": posted, "amount_cents": "100",
         "bank_account_id": "va1",
         # A matched line names its target (bank_lines.matched_to required_when).
         "matched_to": "payments/p1" if status == "matched" else ""}
        for status, posted in (("unmatched", _day(8)), ("", _day(30)), ("matched", _day(40)),
                               ("unmatched", _day(1)), ("suggested", _day(9)),
                               ("unmatched", _day(7)))]
    for rows in out.values():
        for index, row in enumerate(rows):
            row["owner_id"] = OWNERS[index % len(OWNERS)]
    return out


PARENTS = [
    ("products", {"id": "p1", "name": "Widget", "sku": "W-1"}),
    ("orders", {"id": "o1", "number": "SO-1", "customer_name": "C"}),
    ("value_accounts", {"id": "va1", "name": "Current account", "kind": "bank"}),
    ("templates", {"id": "t1", "name": "A template", "body": "b"}),
]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    data = tmp_path_factory.mktemp("differential") / "data"
    objects = data.parent / "objects"
    objects.mkdir(parents=True)
    # app-nav first: a package installed before the registry exists has its
    # attention entries skipped, exactly as on a real box.
    packages = ["app-nav", "app-settings"] + sorted(
        {package for package, _, _ in MIGRATED.values()})
    for package in _closure(packages):
        object_packages.install_package(
            package, root=PACKAGES_ROOT, base_dir=data, object_roots=[objects])
    def present(collection):
        return (data / "schemas" / f"{collection}.json").is_file()

    # The parents the rows' relations must resolve to, then the rows, for
    # whichever of the counted collections the installed packages ship.
    for collection, row in PARENTS:
        if present(collection):
            object_records.create_collection_record(
                collection, row, base_dir=data, preserve_read_only=True)
    for collection, rows in _rows().items():
        if not present(collection):
            continue
        for row in rows:
            # roots: expenses declares a locked check (app-finance 0.19.0),
            # and the record layer finds its object where it was installed.
            object_records.create_collection_record(
                collection, row, base_dir=data, preserve_read_only=True, roots=[objects])
    object_records.create_collection_record(
        "app_settings", {"id": "stuck", "key": "carrier.stuck_days", "value": "7"}, base_dir=data)
    return data


def _old_answer(module, data, identity, monkeypatch):
    """The deleted provider's COUNT, shown only what `identity` may read.

    Except app_settings: a threshold is the box's configuration, the same
    for every viewer, and not one of the rows being counted. (A member may
    not read app_settings; filtering it would have the old provider judge
    their parcels against the default while the box says otherwise.)"""
    access = object_access.Access(identity, base_dir=data)
    real = object_records.read_collection_records

    def visible_only(collection, **kwargs):
        rows = real(collection, **kwargs)
        return rows if collection == "app_settings" else access.visible(collection, rows)

    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(data))
        patch.setattr(object_records, "read_collection_records", visible_only)
        answer = module.COUNT({})
    return {"count": answer["count"], "detail": answer.get("detail", "")}


def _new_rows(data, identity):
    return {row["id"]: row for row in object_attention.rows_for(identity, base_dir=data)}


def test_every_migrated_queue_is_now_a_declaration_and_its_provider_is_gone():
    for attention_id, (package, path, _before) in MIGRATED.items():
        manifest = json.loads((PACKAGES_ROOT / package / "dbbasic-package.json").read_text())
        entry = next(e for e in manifest["attention"] if e["id"] == attention_id)
        assert "object_id" not in entry and entry["collection"], attention_id
        assert not (PACKAGES_ROOT / package / path).exists(), path
        assert all(o["path"] != path for o in manifest["objects"]), path


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_label_link_door_group_and_severity_are_unchanged(site, attention_id):
    package, _, before = MIGRATED[attention_id]
    old = _old_manifest_entry(package, attention_id, before)
    row = object_records.get_collection_record("attention_sources", attention_id, base_dir=site)
    for field in ("label", "path", "nav_id", "group", "severity"):
        assert row[field] == (old.get(field) or {"group": "Apps", "severity": "normal"}.get(field, "")), field
    shown = _new_rows(site, VIEWERS["admin"])[attention_id]
    for field in ("label", "path", "nav_id", "group", "severity"):
        assert shown[field] == row[field]


@pytest.mark.parametrize("viewer", sorted(VIEWERS))
@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_the_declared_count_is_the_old_providers_over_what_the_viewer_may_read(
        site, attention_id, viewer, monkeypatch):
    package, path, before = MIGRATED[attention_id]
    identity = VIEWERS[viewer]
    old = _old_answer(_old_provider(package, path, before), site, identity, monkeypatch)
    new = _new_rows(site, identity)[attention_id]
    assert (int(new["count"]), new["detail"]) == (old["count"], old["detail"])


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_an_admin_sees_exactly_the_number_the_provider_used_to_report(
        site, attention_id, monkeypatch):
    package, path, before = MIGRATED[attention_id]
    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(site))
        old = _old_provider(package, path, before).COUNT({})
    new = _new_rows(site, VIEWERS["admin"])[attention_id]
    assert old["count"] > 0, "the seed must give every queue something to count"
    assert (int(new["count"]), new["detail"]) == (old["count"], old.get("detail", ""))


def test_enforcement_changes_no_shipped_count_for_a_viewer_who_reads_everything(
        site, monkeypatch):
    """With enforcement on a count is taken over the fields the viewer may
    read (tests/test_attention_hidden_fields.py). An admin reads every field
    of every shipped collection, so every shipped queue -- count and
    sentence -- is what it is with enforcement off."""
    def shown():
        return {key: (row["count"], row["detail"])
                for key, row in _new_rows(site, VIEWERS["admin"]).items()}

    monkeypatch.delenv(object_access.PERMISSION_ENFORCEMENT_ENV, raising=False)
    off = shown()
    monkeypatch.setenv(object_access.PERMISSION_ENFORCEMENT_ENV, "true")
    on = shown()
    assert set(MIGRATED) <= set(on)
    assert all(int(on[attention_id][0]) > 0 for attention_id in MIGRATED)
    assert on == off


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_the_intended_difference_a_user_with_no_grant_no_longer_sees_the_queue(
        site, attention_id, monkeypatch):
    """Before: computed with no viewer, shown to every signed-in user. After:
    the rows this user may read, which is none."""
    package, path, before = MIGRATED[attention_id]
    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(site))
        old = _old_provider(package, path, before).COUNT({})
    assert old["count"] > 0
    assert _new_rows(site, VIEWERS["nobody"])[attention_id]["count"] == "0"


def _nav_entries(site, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "nav_entries_under_test", PACKAGES_ROOT / "app-nav" / "objects" / "action" / "nav_entries.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(site))
    return module


def test_the_menu_shows_an_admin_every_queue_and_a_member_only_their_own(site, monkeypatch):
    nav = _nav_entries(site, monkeypatch)
    admin = {row["id"]: row for row in nav.POST({"_identity": VIEWERS["admin"]})["attention"]}
    assert set(MIGRATED) <= set(admin)
    nobody = {row["id"] for row in nav.POST({"_identity": VIEWERS["nobody"]})["attention"]}
    assert not nobody & set(MIGRATED)
    ann = {row["id"]: row for row in nav.POST({"_identity": VIEWERS["ann"]})["attention"]}
    assert ann["expenses_to_approve"]["count"] < admin["expenses_to_approve"]["count"]
    assert nav.POST({"_identity": {}})["attention"] == []


# The providers that stay code (orders_to_pick, products_to_reorder, ... --
# docs/package-authoring.md says why) still compute one number over every
# row. The intended difference for them: it reaches only viewers who may
# read all of those rows, which on the shipped rules is admins.
STAYED_CODE = ("orders_to_pick", "products_to_reorder")


def test_a_providers_global_number_reaches_only_viewers_who_read_every_row(site, monkeypatch):
    for source_id in STAYED_CODE:
        source = object_records.get_collection_record("attention_sources", source_id, base_dir=site)
        assert json.loads(source["reads"]), source_id
        object_records.create_collection_record("attention_counts", {
            "id": source_id, "source_id": source_id, "label": source["label"],
            "path": source["path"], "count": "3", "detail": "everybody's"}, base_dir=site)
    try:
        nav = _nav_entries(site, monkeypatch)
        shown = {viewer: {row["id"] for row in nav.POST({"_identity": identity})["attention"]}
                 for viewer, identity in VIEWERS.items()}
        assert set(STAYED_CODE) <= shown["admin"]
        for viewer in ("manager", "ann", "bob", "nobody"):
            assert not set(STAYED_CODE) & shown[viewer], viewer
    finally:
        for source_id in STAYED_CODE:
            object_records.delete_collection_record("attention_counts", source_id, base_dir=site)
