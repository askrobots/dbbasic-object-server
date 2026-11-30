"""Old provider vs declaration, same data, same viewer.

The attention providers below were deleted in favour of a `collection` +
`where` declaration (object_attention). The claim this file proves is that
nothing a person is shown changed except what the permission rules say
they may not see:

- the label, link, door, group and severity of every migrated queue are
  the ones the old manifest declared;
- for every viewer, the declared count and detail equal what the DELETED
  provider (loaded from 3e3240c, the commit before the migration) answers
  when it is shown only the rows that viewer may read. For an admin that
  is the provider's answer over everything, i.e. exactly the old number;
- the one intended difference, stated rather than hidden: the old number
  was computed with no viewer and shown to every signed-in user, so a
  member with no grant used to see the whole queue and now sees nothing.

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
BEFORE = "3e3240c"

# attention id -> (package, deleted provider path)
MIGRATED = {
    "expenses_to_approve": ("app-finance", "objects/system/expense_attention.py"),
    "time_to_approve": ("app-timers", "objects/system/time_attention.py"),
    "backorders_waiting": ("app-catalog", "objects/system/backorder_attention.py"),
    "disputes_open": ("app-disputes", "objects/system/dispute_attention.py"),
    "scans_to_confirm": ("app-intake", "objects/system/scan_attention.py"),
    "returns_to_disposition": ("app-returns", "objects/system/return_attention.py"),
    "runs_needing_review": ("app-runner", "objects/system/review_attention.py"),
    "bank_lines_unmatched": ("app-banking", "objects/system/bank_attention.py"),
}

VIEWERS = {
    "admin": {"user_id": "ops", "roles": ["admin"]},
    "manager": {"user_id": "meg", "roles": ["manager"]},
    "ann": {"user_id": "ann"},
    "bob": {"user_id": "bob"},
    "nobody": {"user_id": "zed"},
}


def _git_show(path: str) -> str | None:
    try:
        return subprocess.run(["git", "show", f"{BEFORE}:{path}"], cwd=ROOT, check=True,
                              capture_output=True, text=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _old_provider(package: str, path: str):
    source = _git_show(f"packages/{package}/{path}")
    if source is None:
        pytest.skip(f"{BEFORE} is not in this checkout's history")
    spec = importlib.util.spec_from_loader(f"old_{package}_{Path(path).stem}", loader=None)
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, path, "exec"), module.__dict__)
    return module


def _old_manifest_entry(package: str, attention_id: str) -> dict:
    manifest = json.loads(_git_show(f"packages/{package}/dbbasic-package.json"))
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
    packages = ["app-nav"] + sorted({package for package, _ in MIGRATED.values()})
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
            object_records.create_collection_record(
                collection, row, base_dir=data, preserve_read_only=True)
    return data


def _old_answer(module, data, identity, monkeypatch):
    """The deleted provider's COUNT, shown only what `identity` may read."""
    access = object_access.Access(identity, base_dir=data)
    real = object_records.read_collection_records

    def visible_only(collection, **kwargs):
        return access.visible(collection, real(collection, **kwargs))

    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(data))
        patch.setattr(object_records, "read_collection_records", visible_only)
        answer = module.COUNT({})
    return {"count": answer["count"], "detail": answer.get("detail", "")}


def _new_rows(data, identity):
    return {row["id"]: row for row in object_attention.rows_for(identity, base_dir=data)}


def test_every_migrated_queue_is_now_a_declaration_and_its_provider_is_gone():
    for attention_id, (package, path) in MIGRATED.items():
        manifest = json.loads((PACKAGES_ROOT / package / "dbbasic-package.json").read_text())
        entry = next(e for e in manifest["attention"] if e["id"] == attention_id)
        assert "object_id" not in entry and entry["collection"], attention_id
        assert not (PACKAGES_ROOT / package / path).exists(), path
        assert all(o["path"] != path for o in manifest["objects"]), path


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_label_link_door_group_and_severity_are_unchanged(site, attention_id):
    package, _ = MIGRATED[attention_id]
    old = _old_manifest_entry(package, attention_id)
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
    package, path = MIGRATED[attention_id]
    identity = VIEWERS[viewer]
    old = _old_answer(_old_provider(package, path), site, identity, monkeypatch)
    new = _new_rows(site, identity)[attention_id]
    assert (int(new["count"]), new["detail"]) == (old["count"], old["detail"])


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_an_admin_sees_exactly_the_number_the_provider_used_to_report(
        site, attention_id, monkeypatch):
    package, path = MIGRATED[attention_id]
    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(site))
        old = _old_provider(package, path).COUNT({})
    new = _new_rows(site, VIEWERS["admin"])[attention_id]
    assert old["count"] > 0, "the seed must give every queue something to count"
    assert (int(new["count"]), new["detail"]) == (old["count"], old.get("detail", ""))


@pytest.mark.parametrize("attention_id", sorted(MIGRATED))
def test_the_intended_difference_a_user_with_no_grant_no_longer_sees_the_queue(
        site, attention_id, monkeypatch):
    """Before: computed with no viewer, shown to every signed-in user. After:
    the rows this user may read, which is none."""
    package, path = MIGRATED[attention_id]
    with monkeypatch.context() as patch:
        patch.setenv("DBBASIC_DATA_DIR", str(site))
        old = _old_provider(package, path).COUNT({})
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
