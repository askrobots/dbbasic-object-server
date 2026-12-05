"""The harness scenarios: one function per row of the replication plan's
section 6 table. Each takes a Cluster and returns (ok, detail). H0 is
phase 1's; S1-S4 are phase 4's, with the follower's pull stepped by hand
(`pull`, object_replication.pull_once through docker exec) instead of by a
daemon. The rest arrive with the phases that build what they test."""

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

# H0's second stage runs with a small journal bound, so segments rotate and
# the daemon's prune pass deletes old ones while the writes go on.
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


def _write_paths(box, steps: list) -> dict:
    """Every write path of section 2, device tokens included, with exact
    snapshots along the way. Returns the concurrent writers' acked ops and
    the raw tokens issued."""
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
    issued = _step(box, "device tokens", "http", {"requests": [
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["POST", tokens, {"name": "office.example.org"}, [201]],
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["DELETE", tokens + "/office.example.org", None, [200]],
    ]}, steps)
    _snap(box, "s5-tokens")
    last = _step(box, "writes after the last snapshot", "http", {"requests": [
        ["PUT", records % "repl_notes" + "/n1", {"body": "last"}, [200]],
        ["POST", tokens, {"name": "spare.example.org"}, [201]],
    ]}, steps)
    return {"acked": writers["acked_ops"], "issued": issued["issued"] + last["issued"]}


def _finish(box, check: dict, tally: dict) -> str | None:
    """What both stages require; the failure, or None."""
    box.save_logs()
    logs = box.logs_text(box.server) + box.logs_text(box.daemon)
    if "UnjournalledWriteError" in logs or "JournalLockOrderError" in logs:
        return "the tripwire or the lock-order check fired; see the box logs"
    kinds = tally["kinds"]
    expected = (["record/" + name for name in REPLICATED] + ["prune/repl_events"]
                + ["device_token/@device_tokens"])
    missing = [key for key in expected if not kinds.get(key)]
    if missing:
        return f"no journal entries for {missing}: {kinds}"
    if kinds.get("record/repl_seeded") != 3:
        return f"the seed did not journal one create per row: {kinds}"
    if kinds.get("device_token/@device_tokens") != 6:
        return f"tokens: expected 6 device_token entries (2 for each rotation): {kinds}"
    return None


def h0(cluster: Cluster) -> tuple[bool, str]:
    """Two stages, two boxes.

    Unbounded: every write path of section 2 (device tokens included) on a
    box whose journal is never pruned. The whole journal, gapless from entry
    1, replays from EMPTY (and from every snapshot) to every stream's live
    digest, and each write path's entries are checked by content: every
    acked concurrent write, the seed rows, the import, the ids the
    retention prune removed, the sandboxed object's writes, the tokens
    (and no raw token anywhere in the journal).

    Bounded: the same writes with segments small enough to rotate and a
    daemon pruning every second. For every snapshot still in the kept range
    the replay equals the live digests; for every one pruned past,
    read_after says "gone". In both, the chain is unbroken and the tripwire
    never fired."""
    steps: list = []
    # Stage 1: unbounded.
    box = cluster.box("h0", dict(BASE_ENV))
    box.up()
    done = _write_paths(box, steps)
    check = _step(box, "replay from empty and each snapshot", "check", {"streams": STREAMS},
                  steps)
    contents = box.inbox("contents", done)
    tally = box.inbox("tally", {})
    failure = _finish(box, check, tally)
    if failure:
        return False, "unbounded: " + failure
    if not contents.get("ok"):
        return False, f"unbounded: entry contents: {contents.get('problems') or contents}"
    if check["gone"] or ["empty", 0] not in check["kept"] or tally["missed"]:
        return False, f"unbounded: not replayed whole from empty: {check['kept']} {check['gone']}"
    unbounded = (f"unbounded: head {check['chain']['head_seq']}, replayed equal from "
                 f"{', '.join(n for n, _s in check['kept'])}; {contents['entries']} entries "
                 f"checked, {contents['acked']} concurrent acks, prune removed "
                 f"{','.join(contents['removed'])}")
    # Stage 2: bounded.
    box = cluster.box("h0-bounded", {**BASE_ENV, **H0_BOUNDS})
    box.up()
    _write_paths(box, steps)
    box.wait(3)  # the daemon's prune pass (every second) catches up
    check = _step(box, "replay from each kept snapshot", "check", {"streams": STREAMS}, steps)
    tally = box.inbox("tally", {})
    failure = _finish(box, check, tally)
    if failure:
        return False, "bounded: " + failure
    if "Replication journal pruned" not in box.logs_text(box.daemon):
        return False, "bounded: the daemon's prune pass never deleted a segment"
    if not check["gone"]:
        return False, f"bounded: no snapshot was pruned past: {check['bounds']}"
    chain, bounds = check["chain"], check["bounds"]
    return True, (f"{unbounded}. bounded: head {chain['head_seq']}, kept "
                  f"{bounds['oldest_seq']}..{bounds['head_seq']} in {bounds['segments']} "
                  f"segments ({bounds['bytes']} bytes); replayed equal from "
                  f"{', '.join(n for n, _s in check['kept'])}; gone: "
                  f"{', '.join(n for n, _s in check['gone'])}; tally missed {tally['missed']}")


# --- the follower (phase 4) ---------------------------------------------------------------

# What S1-S4 replicate: every collection the fixture creates at install
# (repl_line_totals exists only after a rollup pass), and the token store.
FOLLOWED = ["repl_events", "repl_notes", "repl_seeded", "repl_tags", "@device_tokens"]
RECORDS = "/admin/collections/%s/records"


def _pair(cluster: Cluster, primary_env: dict | None = None):
    """A primary (server and daemon) and a follower (server only: its pull
    is stepped by the scenario), the fixture package on both, the follower
    holding a key the primary issued. Returns (primary, follower)."""
    env = {**BASE_ENV, "DBBASIC_REPLICATION_COLLECTIONS": ",".join(FOLLOWED)}
    primary = cluster.box("primary", {**env, **(primary_env or {})})
    primary.up()
    follower = cluster.box("follower", {
        **env,
        "DBBASIC_FOLLOWER_OF": f"http://{primary.server}:8001",
        "DBBASIC_REPLICATION_ALLOW_HTTP": "true",
        "DBBASIC_FOLLOWER_KEY_FILE": "/data/state/replication/follower.key",
    })
    follower.up(daemon=False)
    for box in (primary, follower):
        result = box.inbox("install", {"package": "repl_fixture", "root": "/harness/packages"})
        if not result.get("ok"):
            raise AssertionError(f"install on {box.name}: {result}")
    issued = primary.inbox("issue_key", {"collections": FOLLOWED})
    if not issued.get("ok"):
        raise AssertionError(f"issue key: {issued.get('status')} {issued.get('body')}")
    incoming = "/data/state/replication/.key-incoming"
    follower.put_secret(incoming, issued["key"].encode("ascii"))
    if not follower.inbox("write_key", {"path": incoming}).get("ok"):
        raise AssertionError("could not store the key on the follower")
    return primary, follower


def _pull(follower) -> dict:
    result = follower.inbox("pull", {"max": 50})
    if not result.get("ok"):
        raise AssertionError(f"pull: {result.get('error')} {result.get('traceback', '')[-600:]}")
    return result


def _writes(box, prefix: str, count: int, *, body: str = "") -> None:
    requests = []
    for n in range(count):
        record_id = f"{prefix}{n}"
        requests.append(["POST", RECORDS % "repl_notes",
                         {"id": record_id, "title": f"t{n}", "body": body}, [201]])
        if n % 3 == 0:
            requests.append(["PUT", RECORDS % "repl_notes" + f"/{record_id}",
                             {"title": f"edited {n}"}, [200]])
        if n % 5 == 0:
            requests.append(["POST", RECORDS % "repl_events",
                             {"id": f"{prefix}e{n}", "created_at": "2026-02-01", "what": "w"},
                             [201]])
    for start in range(0, len(requests), 200):
        result = box.inbox("http", {"requests": requests[start:start + 200]})
        if not result.get("ok"):
            raise AssertionError(f"writes on {box.name}: {result.get('failures')}")


def _converged(primary, follower) -> str | None:
    """None when every followed stream's digest is equal and the follower
    is ok; otherwise what differs."""
    ours = follower.inbox("digests", {"streams": FOLLOWED})
    theirs = primary.inbox("digests", {"streams": FOLLOWED})
    status = follower.inbox("status", {})
    if status.get("state") != "ok":
        return f"follower state {status.get('state')}: {status.get('last_error')}"
    if status.get("seq") != theirs.get("head"):
        return f"follower at {status.get('seq')}, primary head {theirs.get('head')}"
    differ = [name for name in FOLLOWED
              if ours["digests"][name] != theirs["digests"][name]]
    return f"digests differ: {differ}" if differ else None


def s1(cluster: Cluster) -> tuple[bool, str]:
    """Steady writes with the follower pulling between them: converged, and
    the follower's change log equals the primary's line for line."""
    primary, follower = _pair(cluster)
    first = _pull(follower)
    for round_no in range(5):
        _writes(primary, f"r{round_no}-", 30)
        tokens = primary.inbox("http", {"requests": [
            ["POST", "/admin/device-tokens", {"name": f"d{round_no}.example.org"}, [201]]]})
        if not tokens.get("ok"):
            return False, f"token issue: {tokens.get('failures')}"
        _pull(follower)
    problem = _converged(primary, follower)
    if problem:
        return False, problem
    for collection in ("repl_notes", "repl_events"):
        theirs = primary.inbox("changelog", {"collection": collection})["lines"]
        ours = follower.inbox("changelog", {"collection": collection})["lines"]
        if ours != theirs:
            return False, (f"{collection} change log: follower {len(ours)} lines, "
                           f"primary {len(theirs)}")
    status = follower.inbox("status", {})
    return True, (f"converged at seq {status['seq']} after 5 rounds; reseeds "
                  f"{status['reseeds']} (the first seed: {first['reseeded']}); change logs equal")


def s2(cluster: Cluster) -> tuple[bool, str]:
    """The follower is down for 300 writes, then pulls: converged without a
    reseed (state never reseeding)."""
    primary, follower = _pair(cluster)
    _writes(primary, "before-", 10)
    _pull(follower)
    reseeds = follower.inbox("status", {})["reseeds"]
    follower.stop()
    _writes(primary, "down-", 300)
    follower.start()
    result = _pull(follower)
    states = {summary["state"] for summary in result["summaries"]}
    if result["reseeded"] or result["status"]["reseeds"] != reseeds or "reseeding" in states:
        return False, f"it reseeded: {result['summaries'][:3]}"
    problem = _converged(primary, follower)
    if problem:
        return False, problem
    applied = sum(summary["applied"] for summary in result["summaries"])
    return True, (f"caught up {applied} entries in {len(result['summaries'])} pull(s) with no "
                  f"reseed; seq {result['status']['seq']}")


S3_BOUNDS = {
    "DBBASIC_REPLICATION_SEGMENT_BYTES": "16384",
    "DBBASIC_REPLICATION_JOURNAL_MAX_BYTES": "65536",
    "DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS": "1",
}


def s3(cluster: Cluster) -> tuple[bool, str]:
    """The follower is down while the primary writes past its 64 KiB journal
    bound (its daemon prunes every second): one 410, exactly one reseed,
    converged."""
    primary, follower = _pair(cluster, S3_BOUNDS)
    _writes(primary, "before-", 10)
    _pull(follower)
    reseeds = follower.inbox("status", {})["reseeds"]
    follower.stop()
    _writes(primary, "past-", 400, body="x" * 200)
    primary.wait(4)  # the daemon's prune pass
    follower.start()
    result = _pull(follower)
    if result["reseeded"] != 1 or result["status"]["reseeds"] != reseeds + 1:
        return False, f"expected exactly one reseed: {result['summaries'][:3]}"
    _writes(primary, "after-", 10)
    _pull(follower)
    problem = _converged(primary, follower)
    if problem:
        return False, problem
    return True, (f"one reseed after the journal was pruned past the follower; converged at "
                  f"seq {follower.inbox('status', {})['seq']}")


def s4(cluster: Cluster) -> tuple[bool, str]:
    """A 10 s partition while the primary writes: the follower's pulls are
    `unreachable`, a write sent to the follower is 409 naming the primary,
    seconds_since_last_ok grows; after the partition heals it converges."""
    primary, follower = _pair(cluster)
    _writes(primary, "before-", 10)
    _pull(follower)
    follower.disconnect()
    started = follower.inbox("status", {})
    _writes(primary, "cut-", 60)
    cut = _pull(follower)
    if cut["summaries"][-1]["state"] != "unreachable":
        return False, f"while cut off: {cut['summaries'][-1]}"
    refused = follower.inbox("http", {"requests": [
        ["POST", RECORDS % "repl_notes", {"id": "on-the-follower"}, [409]],
        ["POST", "/admin/device-tokens", {"name": "nope.example.org"}, [409]]]})
    if not refused.get("ok"):
        return False, f"a follower write was not 409: {refused.get('failures')}"
    primary.wait(10)
    later = follower.inbox("status", {})
    grew = (later.get("seconds_since_last_ok") or 0) - (started.get("seconds_since_last_ok") or 0)
    if grew < 9:
        return False, f"seconds_since_last_ok grew by {grew}"
    follower.connect()
    _writes(primary, "healed-", 10)
    _pull(follower)
    problem = _converged(primary, follower)
    if problem:
        return False, problem
    return True, (f"unreachable while cut off ({cut['status']['last_error']}); follower writes "
                  f"409; seconds_since_last_ok grew {grew}s; converged after the heal")


SCENARIOS: dict[str, Callable[[Cluster], tuple[bool, str]]] = {
    "H0": h0, "S1": s1, "S2": s2, "S3": s3, "S4": s4}
