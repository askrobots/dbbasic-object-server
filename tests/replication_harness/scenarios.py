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

STREAMS = REPLICATED + ["@device_tokens"]

BASE_ENV = {
    "DBBASIC_ENABLE_REPLICATION": "true",
    "DBBASIC_REPLICATION_COLLECTIONS": ",".join(STREAMS),
    "DBBASIC_PACKAGES_DIR": "/harness/packages",
    "DBBASIC_ENABLE_SOURCE_WRITES": "true",
}

# H0 runs with a small journal bound, so segments rotate and the daemon's
# prune pass deletes old ones while the writes go on.
H0_BOUNDS = {
    "DBBASIC_REPLICATION_SEGMENT_BYTES": "16384",
    "DBBASIC_REPLICATION_JOURNAL_MAX_BYTES": "65536",
    "DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS": "1",
}


def _step(box, label: str, command: str, args: dict, steps: list) -> dict:
    result = box.inbox(command, args)
    steps.append((label, bool(result.get("ok"))))
    if not result.get("ok"):
        raise AssertionError(f"{label}: {result}")
    if command not in ("tally", "snapshot", "check"):
        box.inbox("tally", {})  # what this step journalled, before a prune can take it
    return result


def _snap(box, name: str) -> dict:
    result = box.inbox("snapshot", {"name": name, "streams": STREAMS})
    if not result.get("ok"):
        raise AssertionError(f"snapshot {name}: {result}")
    return result


def h0(cluster: Cluster) -> tuple[bool, str]:
    """Every write path of section 2 on one box, device tokens included,
    with a journal bound small enough that segments rotate and the daemon
    prunes during the run. Snapshots are taken (exactly, under every
    stream's lock) along the way. At the end, for every snapshot still in
    the kept range, the journal replayed from it equals the live digest of
    every stream; for every one pruned past, read_after says "gone". The
    kept range is gapless with an unbroken chain, and the tripwire never
    fired."""
    box = cluster.box("h0", {**BASE_ENV, **H0_BOUNDS})
    box.up()
    steps: list = []
    _snap(box, "s0-empty")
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
    _snap(box, "s1-http")
    # Eight concurrent writers over the two uvicorn workers.
    writers = _step(box, "8 concurrent writers", "writers",
                    {"threads": 8, "ops": 15, "collection": "repl_notes"}, steps)
    _snap(box, "s2-writers")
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
    _snap(box, "s3-import")
    # Row 8: retention prune; row 9: compaction (physical only).
    _step(box, "prune", "prune", {"collection": "repl_events", "keep_newer_than": "2026-01-06"},
          steps)
    _step(box, "compaction", "http", {"requests": [
        ["POST", "/admin/collections/repl_events/compact", {}, [200]]]}, steps)
    # A sandboxed user object writing through a system object.
    _step(box, "sandboxed object write", "sandbox", {"ids": ["sb1", "sb2"]}, steps)
    _snap(box, "s4-sandbox")
    # Rows 13-14: device tokens issued, rotated and revoked over HTTP.
    tokens = "/admin/device-tokens"
    _step(box, "device tokens", "http", {"requests": [
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["POST", tokens, {"name": "office.example.org"}, [201]],
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["DELETE", tokens + "/office.example.org", None, [200]],
    ]}, steps)
    _snap(box, "s5-tokens")
    _step(box, "writes after the last snapshot", "http", {"requests": [
        ["PUT", records % "repl_notes" + "/n1", {"body": "last"}, [200]],
        ["POST", tokens, {"name": "spare.example.org"}, [201]],
    ]}, steps)
    # Give the daemon's prune pass (every second) time to catch up.
    box.wait(3)
    # The replay proof, over every kept range.
    check = _step(box, "replay from each kept snapshot", "check", {"streams": STREAMS}, steps)
    tally = box.inbox("tally", {})
    box.save_logs()
    logs = box.logs_text(box.server) + box.logs_text(box.daemon)
    tripped = "UnjournalledWriteError" in logs or "JournalLockOrderError" in logs
    if tripped:
        return False, "the tripwire or the lock-order check fired; see the box logs"
    if "Replication journal pruned" not in box.logs_text(box.daemon):
        return False, "the daemon's prune pass never deleted a segment"
    if not check["gone"]:
        return False, f"no snapshot was pruned past: {check['bounds']}"
    kinds = tally["kinds"]
    expected = (["record/" + name for name in REPLICATED] + ["prune/repl_events"]
                + ["device_token/@device_tokens"])
    missing = [key for key in expected if not kinds.get(key)]
    if missing:
        return False, f"no journal entries for {missing}: {kinds}"
    if kinds.get("record/repl_seeded") != 3:
        return False, f"the seed did not journal one create per row: {kinds}"
    if kinds.get("device_token/@device_tokens") != 6:
        return False, f"tokens: expected 6 device_token entries (2 for each rotation): {kinds}"
    chain, bounds = check["chain"], check["bounds"]
    return True, (f"head {chain['head_seq']}, kept {bounds['oldest_seq']}..{bounds['head_seq']} "
                  f"in {bounds['segments']} segments ({bounds['bytes']} bytes), epoch {chain['epoch']}; "
                  f"replayed equal from {', '.join(n for n, _s in check['kept'])}; "
                  f"gone: {', '.join(n for n, _s in check['gone'])}; "
                  f"{writers['acked']} concurrent acks, {len(STREAMS)} streams; "
                  f"tally missed {tally['missed']}; "
                  f"by kind: {', '.join(f'{k}={v}' for k, v in sorted(kinds.items()))}")


SCENARIOS: dict[str, Callable[[Cluster], tuple[bool, str]]] = {"H0": h0}
