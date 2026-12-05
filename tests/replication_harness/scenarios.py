"""The harness scenarios: one function per row of the replication plan's
section 6 table. Each takes a Cluster and returns (ok, detail). Phase 1 has
H0 only; S1-S12 arrive with the phases that build what they test."""

from __future__ import annotations

from typing import Callable

from cluster import Cluster

REPLICATED = [
    "repl_notes", "repl_events", "repl_tags", "repl_invoices", "repl_lines",
    "repl_seeded", "repl_imported", "repl_line_totals",
]

BASE_ENV = {
    "DBBASIC_ENABLE_REPLICATION": "true",
    "DBBASIC_REPLICATION_COLLECTIONS": ",".join(REPLICATED),
    "DBBASIC_PACKAGES_DIR": "/harness/packages",
    "DBBASIC_ENABLE_SOURCE_WRITES": "true",
}


def _step(box, label: str, command: str, args: dict, steps: list) -> dict:
    result = box.inbox(command, args)
    steps.append((label, bool(result.get("ok"))))
    if not result.get("ok"):
        raise AssertionError(f"{label}: {result}")
    return result


def h0(cluster: Cluster) -> tuple[bool, str]:
    """Every write path of section 2 on one box, then the journal alone is
    replayed into an empty data directory: equal digests, gapless seq, an
    unbroken chain, and the tripwire never fired."""
    box = cluster.box("h0", BASE_ENV)
    box.up()
    steps: list = []
    records = "/admin/collections/%s/records"
    # Row 10: a package seed into a fresh collection (and the schemas).
    _step(box, "package install + seed", "install",
          {"package": "repl_fixture", "root": "/harness/packages"}, steps)
    # Rows 1-3 over HTTP, a unique field refusing a duplicate, an append-mode
    # collection, and the rollup parent's nested updates (row 4).
    requests = [
        ["POST", records % "repl_notes", {"id": "n1", "title": "first"}, [200, 201]],
        ["PUT", records % "repl_notes" + "/n1", {"body": "edited"}, [200]],
        ["POST", records % "repl_notes", {"id": "n2", "title": "gone soon"}, [200, 201]],
        ["DELETE", records % "repl_notes" + "/n2", None, [200]],
        ["POST", records % "repl_tags", {"id": "t1", "slug": "alpha"}, [200, 201]],
        ["POST", records % "repl_tags", {"id": "t2", "slug": "alpha"}, [409, 400, 422]],
        ["POST", records % "repl_invoices", {"id": "i1", "customer": "Acme"}, [200, 201]],
        ["POST", records % "repl_invoices", {"id": "i2", "customer": "Bolt"}, [200, 201]],
    ]
    for n in range(6):
        requests.append(["POST", records % "repl_lines",
                         {"id": f"l{n}", "invoice_id": f"i{n % 2 + 1}", "amount_cents": str(100 + n)},
                         [200, 201]])
    requests.append(["PUT", records % "repl_lines" + "/l0", {"amount_cents": "999"}, [200]])
    requests.append(["DELETE", records % "repl_lines" + "/l1", None, [200]])
    for n in range(12):
        requests.append(["POST", records % "repl_events",
                         {"id": f"e{n}", "created_at": f"2026-01-{n + 1:02d}", "what": "event"},
                         [200, 201]])
    requests.append(["PUT", records % "repl_events" + "/e11", {"what": "edited"}, [200]])
    _step(box, "HTTP writes", "http", {"requests": requests}, steps)
    # Eight concurrent writers over the two uvicorn workers.
    writers = _step(box, "8 concurrent writers", "writers",
                    {"threads": 8, "ops": 15, "collection": "repl_notes"}, steps)
    # Row 5: recompute_computed_fields; row 6: a rollup pass (record_changes=False).
    _step(box, "recompute computed fields", "recompute", {"collection": "repl_invoices"}, steps)
    _step(box, "rollup pass", "rollup", {"definition": {
        "id": "line_totals", "source_collection": "repl_lines",
        "target_collection": "repl_line_totals", "group_by": '["invoice_id"]',
        "metrics": '[{"op": "sum", "field": "amount_cents", "as": "total"}]',
        "refresh_interval_seconds": "60"}}, steps)
    _step(box, "rollup pass again (updates)", "http", {"requests": [
        ["PUT", records % "repl_lines" + "/l2", {"amount_cents": "5"}, [200]]]}, steps)
    _step(box, "rollup recompute", "rollup", {"definition": {
        "id": "line_totals", "source_collection": "repl_lines",
        "target_collection": "repl_line_totals", "group_by": '["invoice_id"]',
        "metrics": '[{"op": "sum", "field": "amount_cents", "as": "total"}]',
        "refresh_interval_seconds": "60"}}, steps)
    # Row 7: a bulk import, creates then updates.
    rows = [{"id": f"m{n}", "name": f"imported {n}"} for n in range(5)]
    _step(box, "import", "import", {"collection": "repl_imported", "rows": rows}, steps)
    rows[0]["name"] = "imported again"
    _step(box, "import update", "import", {"collection": "repl_imported", "rows": rows}, steps)
    # Row 8: retention prune; row 9: compaction (physical only).
    _step(box, "prune", "prune", {"collection": "repl_events", "keep_newer_than": "2026-01-06"},
          steps)
    _step(box, "compaction", "http", {"requests": [
        ["POST", "/admin/collections/repl_events/compact", {}, [200]]]}, steps)
    # A sandboxed user object writing through a system object.
    _step(box, "sandboxed object write", "sandbox", {"ids": ["sb1", "sb2"]}, steps)
    # The replay proof.
    check = _step(box, "replay into an empty directory", "check", {"collections": REPLICATED},
                  steps)
    box.save_logs()
    logs = box.logs_text(box.server) + box.logs_text(box.daemon)
    tripped = "UnjournalledWriteError" in logs or "JournalLockOrderError" in logs
    if tripped:
        return False, "the tripwire or the lock-order check fired; see the box logs"
    kinds = check["entries_by_kind"]
    expected = ["record/" + name for name in REPLICATED] + ["prune/repl_events"]
    missing = [key for key in expected if not kinds.get(key)]
    if missing:
        return False, f"no journal entries for {missing}: {kinds}"
    if kinds.get("record/repl_seeded") != 3:
        return False, f"the seed did not journal one create per row: {kinds}"
    chain = check["chain"]
    return True, (f"{chain['count']} entries, head {chain['head_seq']}, epoch {chain['epoch']}, "
                  f"{writers['acked']} concurrent acks, {len(REPLICATED)} collections replayed equal; "
                  f"by kind: {', '.join(f'{k}={v}' for k, v in sorted(kinds.items()))}")


SCENARIOS: dict[str, Callable[[Cluster], tuple[bool, str]]] = {"H0": h0}
