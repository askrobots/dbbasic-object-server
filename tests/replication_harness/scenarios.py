"""The harness scenarios: one function per row of the replication plan's
section 6 table. Each takes a Cluster and returns (ok, detail). H0 is
phase 1's. S1-S4 were phase 4's, stepping pull_once by hand; since phase 5
the follower's own daemon pulls (every 0.5 s) and they wait for it, as do
S5, S10 and S12. The rest arrive with the phases that build what they
test."""

from __future__ import annotations

import time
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


# --- the follower (phases 4 and 5) ---------------------------------------------------------

# What the follower scenarios replicate: every collection the fixture creates
# at install (repl_line_totals exists only after a rollup pass), and the token
# store.
FOLLOWED = ["repl_events", "repl_notes", "repl_seeded", "repl_tags", "@device_tokens"]
RECORDS = "/admin/collections/%s/records"
# The follower's daemon: a poll every 0.5 s, a digest pass every 2 s (and
# when idle after catching up).
DAEMON_ARGS = ("--interval", "0.5")
FOLLOWER_DAEMON_ENV = {"DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS": "2"}
CONVERGE_SECONDS = 45
ATTENTION_SCHEMA = "packages/app-nav/schemas/attention_counts.json"


def _pair(cluster: Cluster, primary_env: dict | None = None, *, attention: bool = False,
          followed: list[str] | None = None, follower_env: dict | None = None,
          packages: tuple[tuple[str, str], ...] = ()):
    """A primary (server and daemon) and a follower (server and daemon), the
    fixture package on both, the follower holding a key the primary issued.
    The follower's daemon starts once the key is in place. Returns
    (primary, follower)."""
    followed = followed or FOLLOWED
    env = {**BASE_ENV, "DBBASIC_REPLICATION_COLLECTIONS": ",".join(followed)}
    primary = cluster.box("primary", {**env, **(primary_env or {})})
    primary.up()
    follower = cluster.box("follower", {
        **env, **FOLLOWER_DAEMON_ENV, **(follower_env or {}),
        "DBBASIC_FOLLOWER_OF": url(primary),
        "DBBASIC_REPLICATION_ALLOW_HTTP": "true",
        "DBBASIC_FOLLOWER_KEY_FILE": KEY_FILE,
    })
    follower.up(daemon=False)
    for box in (primary, follower):
        for package, root in (("repl_fixture", "/harness/packages"), *packages):
            result = box.inbox("install", {"package": package, "root": root})
            if not result.get("ok"):
                raise AssertionError(f"install {package} on {box.name}: {result}")
    if attention:
        added = follower.inbox("add_schema", {"path": ATTENTION_SCHEMA,
                                              "collection": "attention_counts"})
        if not added.get("ok"):
            raise AssertionError(f"attention_counts on the follower: {added}")
    _give_key(primary, follower, followed)
    follower.start_daemon(DAEMON_ARGS)
    return primary, follower


KEY_FILE = "/data/state/replication/follower.key"


def url(box) -> str:
    return f"http://{box.server}:8001"


def _give_key(primary, follower, collections: list[str], *, path: str | None = None) -> str:
    """A key ``primary`` issues, stored on ``follower`` (at ``path``, or its
    follower key file). Returns the key id."""
    issued = primary.inbox("issue_key", {"collections": collections})
    if not issued.get("ok"):
        raise AssertionError(f"issue key: {issued.get('status')} {issued.get('body')}")
    if path is not None:
        follower.put_secret(path, issued["key"].encode("ascii"))
        return issued["key_id"]
    incoming = "/data/state/replication/.key-incoming"
    follower.put_secret(incoming, issued["key"].encode("ascii"))
    if not follower.inbox("write_key", {"path": incoming}).get("ok"):
        raise AssertionError("could not store the key on the follower")
    return issued["key_id"]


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


def _converged(primary, follower, streams: list[str] | None = None) -> str | None:
    """None when every followed stream's digest is equal, the follower is
    at the primary's head and ok; otherwise what differs."""
    streams = streams or FOLLOWED
    ours = follower.inbox("digests", {"streams": streams})
    theirs = primary.inbox("digests", {"streams": streams})
    status = follower.inbox("status", {})
    if status.get("state") != "ok":
        return f"follower state {status.get('state')}: {status.get('last_error')}"
    if status.get("seq") != theirs.get("head"):
        return f"follower at {status.get('seq')}, primary head {theirs.get('head')}"
    differ = [name for name in streams
              if ours["digests"][name] != theirs["digests"][name]]
    return f"digests differ: {differ}" if differ else None


def _wait_converged(primary, follower, seconds: float = CONVERGE_SECONDS,
                    streams: list[str] | None = None) -> tuple[str | None, float]:
    """Wait for the follower's daemon to converge: (problem or None, seconds taken)."""
    start = time.time()
    problem = _converged(primary, follower, streams)
    while problem and time.time() - start < seconds:
        time.sleep(0.5)
        problem = _converged(primary, follower, streams)
    return problem, time.time() - start


def _wait_state(follower, states: set[str], seconds: float = 20) -> tuple[dict, float]:
    start = time.time()
    status = follower.inbox("status", {})
    while status.get("state") not in states and time.time() - start < seconds:
        time.sleep(0.5)
        status = follower.inbox("status", {})
    return status, time.time() - start


def _reseed_lines(follower) -> int:
    return follower.logs_text(follower.daemon).count("after a reseed")


def s1(cluster: Cluster) -> tuple[bool, str]:
    """Steady writes while the follower's daemon pulls: converged, and the
    follower's change log equals the primary's line for line."""
    primary, follower = _pair(cluster)
    # The first seed copies rows, not the change log (a reseed never does),
    # so the writes whose lines are compared come after it.
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"first seed: {problem}"
    for round_no in range(5):
        _writes(primary, f"r{round_no}-", 30)
        tokens = primary.inbox("http", {"requests": [
            ["POST", "/admin/device-tokens", {"name": f"d{round_no}.example.org"}, [201]]]})
        if not tokens.get("ok"):
            return False, f"token issue: {tokens.get('failures')}"
    problem, took = _wait_converged(primary, follower)
    if problem:
        return False, problem
    for collection in ("repl_notes", "repl_events"):
        theirs = primary.inbox("changelog", {"collection": collection})["lines"]
        ours = follower.inbox("changelog", {"collection": collection})["lines"]
        if ours != theirs:
            return False, (f"{collection} change log: follower {len(ours)} lines, "
                           f"primary {len(theirs)}")
    status = follower.inbox("status", {})
    return True, (f"the daemon converged at seq {status['seq']} {took:.1f}s after 5 rounds; "
                  f"reseeds {status['reseeds']} (the first seed); change logs equal")


def s2(cluster: Cluster) -> tuple[bool, str]:
    """The follower (server and daemon) is down for 300 writes, then
    started: its daemon converges without a reseed."""
    primary, follower = _pair(cluster)
    _writes(primary, "before-", 10)
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    reseeds, lines = follower.inbox("status", {})["reseeds"], _reseed_lines(follower)
    follower.stop_daemon()
    follower.stop()
    _writes(primary, "down-", 300)
    follower.start()
    follower.start_daemon()
    problem, took = _wait_converged(primary, follower)
    if problem:
        return False, problem
    status = follower.inbox("status", {})
    if status["reseeds"] != reseeds or _reseed_lines(follower) != lines:
        return False, f"it reseeded: reseeds {reseeds} -> {status['reseeds']}"
    return True, f"caught up in {took:.1f}s with no reseed; seq {status['seq']}"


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
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    reseeds = follower.inbox("status", {})["reseeds"]
    follower.stop_daemon()
    _writes(primary, "past-", 400, body="x" * 200)
    primary.wait(4)  # the primary daemon's prune pass
    follower.start_daemon()
    _writes(primary, "after-", 10)
    problem, took = _wait_converged(primary, follower)
    if problem:
        return False, problem
    status = follower.inbox("status", {})
    gone = sum(1 for line in primary.logs_text(primary.server).splitlines()
               if "/replication/changes" in line and '" 410' in line)
    if status["reseeds"] != reseeds + 1 or gone != 1:
        return False, f"expected one 410 and one reseed: {gone} 410s, reseeds {status['reseeds']}"
    return True, (f"one 410 and one reseed after the journal was pruned past the follower; "
                  f"converged in {took:.1f}s at seq {status['seq']}")


def s4(cluster: Cluster) -> tuple[bool, str]:
    """A 10 s partition while the primary writes: the follower's pulls are
    `unreachable`, a write sent to the follower is 409 naming the primary,
    seconds_since_last_ok grows; after the partition heals it converges."""
    primary, follower = _pair(cluster)
    _writes(primary, "before-", 10)
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    follower.disconnect(daemon=True)
    started = follower.inbox("status", {})
    _writes(primary, "cut-", 60)
    cut, _waited = _wait_state(follower, {"unreachable"})
    if cut.get("state") != "unreachable":
        return False, f"while cut off: {cut}"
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
    follower.connect(daemon=True)
    _writes(primary, "healed-", 10)
    problem, took = _wait_converged(primary, follower)
    if problem:
        return False, problem
    return True, (f"unreachable while cut off ({cut['last_error']}); follower writes 409; "
                  f"seconds_since_last_ok grew {grew}s; converged {took:.1f}s after the heal")


def s5(cluster: Cluster) -> tuple[bool, str]:
    """The primary is killed (-9) in the middle of concurrent writes and
    started again, with no promotion: its startup settle (the plan's
    redo_tail) leaves a journal that replays to its live data, every write
    it acknowledged is there, and the follower converges with no
    divergence."""
    primary, follower = _pair(cluster)
    _writes(primary, "before-", 10)
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    log = "/tmp/repl-s5-acked.jsonl"
    writers = primary.inbox_background("writers", {"threads": 8, "ops": 200,
                                                    "collection": "repl_notes", "log": log})
    time.sleep(1.5)
    primary.kill()
    writers.wait(timeout=60)
    primary.start()
    acked = primary.inbox("acked", {"path": log})["acked"]
    if not acked:
        return False, "no write was acknowledged before the kill"
    ids = sorted({record_id for _method, record_id in acked})
    present = primary.inbox("present", {"collection": "repl_notes", "ids": ids})
    if not present.get("ok"):
        return False, f"acknowledged writes missing on the primary: {present.get('missing')}"
    check = primary.inbox("check", {"streams": ["repl_notes", "repl_seeded"]})
    if not check.get("ok"):
        return False, (f"the journal does not replay to the live data after the restart: "
                       f"{check.get('mismatched')} {check.get('errors')} gapless "
                       f"{check.get('gapless')}")
    problem, took = _wait_converged(primary, follower)
    if problem:
        return False, problem
    status = follower.inbox("status", {})
    if status.get("divergence"):
        return False, f"divergence: {status['divergence']}"
    settled = [line.strip() for line in primary.logs_text(primary.server).splitlines()
               if "journal tail" in line]
    return True, (f"killed after {len(acked)} acked writes; all present; journal replays to the "
                  f"live data (head {check['chain']['head_seq']}); startup settle said "
                  f"{settled[-1] if settled else 'nothing to undo'}; follower converged in "
                  f"{took:.1f}s, no divergence")


def s10(cluster: Cluster) -> tuple[bool, str]:
    """One follower row edited by hand.

    With no further entry for it, the digest pass reports it (kind
    ``digest``) within one pass. After a reseed, another row is edited by
    hand while the follower's daemon is down and the primary then updates
    it: the next pull stops ``diverged`` with both revs, the row is left as
    the hand made it, and there is an ops event and one attention item. The
    primary is unaffected throughout."""
    primary, follower = _pair(cluster, attention=True)
    _writes(primary, "n-", 12)
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    # The digest: no entry will ever touch n-1 again.
    edit = follower.inbox("hand_edit", {"collection": "repl_notes", "id": "n-1",
                                        "field": "title", "value": "by hand"})
    if not edit.get("ok"):
        return False, f"hand edit: {edit}"
    digest_status, digest_took = _wait_state(follower, {"diverged"}, seconds=15)
    divergence = digest_status.get("divergence") or {}
    if digest_status.get("state") != "diverged" or divergence.get("kind") != "digest" \
            or divergence.get("stream") != "repl_notes":
        return False, f"the digest pass did not report the edit: {digest_status}"
    if digest_took > 2 + 3:  # one digest interval and a poll or two
        return False, f"reported only after {digest_took:.1f}s"
    if not follower.inbox("reseed", {}).get("ok"):
        return False, "reseed request failed"
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"after the reseed: {problem}"
    # The entry: the row is edited while nothing pulls, then the primary moves it.
    follower.stop_daemon()
    edit = follower.inbox("hand_edit", {"collection": "repl_notes", "id": "n-2",
                                        "field": "title", "value": "by hand"})
    if not edit.get("ok"):
        return False, f"second hand edit: {edit}"
    moved = primary.inbox("http", {"requests": [
        ["PUT", RECORDS % "repl_notes" + "/n-2", {"title": "from the primary"}, [200]]]})
    if not moved.get("ok"):
        return False, f"primary update: {moved.get('failures')}"
    follower.start_daemon()
    status, _took = _wait_state(follower, {"diverged"}, seconds=20)
    divergence = status.get("divergence") or {}
    if status.get("state") != "diverged" or divergence.get("kind") != "record" \
            or divergence.get("id") != "n-2":
        return False, f"the entry did not stop the pull: {status}"
    if not divergence.get("expected_rev") or not divergence.get("local_rev") \
            or divergence["expected_rev"] == divergence["local_rev"]:
        return False, f"the divergence does not carry both revs: {divergence}"
    row = follower.inbox("row", {"collection": "repl_notes", "id": "n-2"}).get("row") or {}
    if row.get("title") != "by hand":
        return False, f"the follower's row was overwritten: {row}"
    events = [e for e in follower.inbox("ops", {"kind": "replication"})["events"]
              if "follower_diverged" in str(e)]
    if len(events) != 2:
        return False, f"expected one ops event per divergence (2): {len(events)}"
    time.sleep(1.5)  # a few more polls: still one item
    items = [r for r in follower.inbox("attention", {})["rows"]
             if r.get("id") == "replication_follower"]
    if len(items) != 1 or "n-2" not in items[0].get("detail", ""):
        return False, f"attention items: {items}"
    theirs = primary.inbox("row", {"collection": "repl_notes", "id": "n-2"}).get("row") or {}
    later = primary.inbox("http", {"requests": [
        ["POST", RECORDS % "repl_notes", {"id": "after", "title": "ok"}, [201]]]})
    if theirs.get("title") != "from the primary" or not later.get("ok"):
        return False, f"the primary was affected: {theirs} {later.get('failures')}"
    return True, (f"digest pass reported the untouched row in {digest_took:.1f}s; the entry "
                  f"stopped the pull with revs {divergence['expected_rev'][:8]}/"
                  f"{divergence['local_rev'][:8]}; row kept; 2 ops events; 1 attention item; "
                  f"primary unaffected")


def s12(cluster: Cluster) -> tuple[bool, str]:
    """A replication key on a records route is 401; a schema that differs on
    the follower stops the pull (schema_mismatch) with nothing applied; a
    key whose scope does not cover what the follower follows is 403
    (unauthorized), the data kept."""
    primary, follower = _pair(cluster)
    _writes(primary, "a-", 5)
    problem, _took = _wait_converged(primary, follower)
    if problem:
        return False, f"before: {problem}"
    for path in ("/admin/collections/repl_notes/records", "/collections/repl_notes/records"):
        answer = follower.inbox("key_call", {"path": path})
        if answer.get("status") != 401:
            return False, f"drk_ key on {path}: {answer}"
    # The schema.
    before = follower.inbox("status", {})
    digests = follower.inbox("digests", {"streams": FOLLOWED})["digests"]
    altered = follower.inbox("alter_schema", {"collection": "repl_notes", "field": "extra"})
    if not altered.get("ok"):
        return False, f"alter schema: {altered}"
    _writes(primary, "b-", 5)
    status, _took = _wait_state(follower, {"schema_mismatch"})
    if status.get("state") != "schema_mismatch":
        return False, f"a differing schema did not stop the pull: {status}"
    after = follower.inbox("digests", {"streams": FOLLOWED})["digests"]
    if status.get("seq") != before.get("seq") or after != digests:
        return False, f"something was applied: seq {before.get('seq')} -> {status.get('seq')}"
    follower.inbox("restore_schema", {"collection": "repl_notes", "schema": altered["before"]})
    # The scope: a key for repl_notes only.
    _give_key(primary, follower, ["repl_notes"])
    follower.inbox("reseed", {})
    status, _took = _wait_state(follower, {"unauthorized"})
    if status.get("state") != "unauthorized" or "403" not in str(status.get("last_error")):
        return False, f"a key out of scope: {status}"
    kept = follower.inbox("digests", {"streams": FOLLOWED})["digests"]
    if kept != digests:
        return False, "the data was not kept when the key was refused"
    return True, ("drk_ on records routes 401; differing schema stopped the pull with nothing "
                  f"applied; out-of-scope key: {status.get('last_error')}; data kept")


# --- phase 6: promotion, fencing, rejoin ------------------------------------------------------
#
# S6-S9 are one story on three boxes, told once: the primary P (probing its
# peer F), the follower F that is promoted, and a third box T that follows P
# and has pulled more of it than F has. S6, S7, S8 and S9 each report their
# own row of it; whichever runs first tells the story, and the others report
# from it (their time is then near zero).

PEER_KEY_FILE = "/data/state/replication/peer.key"
TAIL = 10
_STORY: dict = {}


def _kill(box) -> None:
    for container in (box.server, box.daemon):
        box.cluster.sh("kill", "-s", "KILL", container, check=False)


def _role(box) -> dict:
    result = box.inbox("role", {})
    if not result.get("ok"):
        raise AssertionError(f"role on {box.name}: {result}")
    return result


def _http(box, requests: list, what: str) -> dict:
    result = box.inbox("http", {"requests": requests})
    if not result.get("ok"):
        raise AssertionError(f"{what} on {box.name}: {result.get('failures')}")
    return result


def _notes(prefix: str, count: int, ok: int = 201) -> list:
    return [["POST", RECORDS % "repl_notes", {"id": f"{prefix}{n}", "title": "t"}, [ok]]
            for n in range(count)]


def _missing(box, ids: list[str]) -> list[str]:
    return box.inbox("present", {"collection": "repl_notes", "ids": ids}).get("missing", [])


def _story(cluster: Cluster) -> dict:
    rows: dict = {}
    env = {**BASE_ENV, "DBBASIC_REPLICATION_COLLECTIONS": ",".join(FOLLOWED),
           "DBBASIC_REPLICATION_ALLOW_HTTP": "true"}
    primary = cluster.box("primary", {
        **env, "DBBASIC_REPLICATION_PEER_KEY_FILE": PEER_KEY_FILE,
        "DBBASIC_REPLICATION_PROBE_SECONDS": "1"})
    follower_env = {**env, **FOLLOWER_DAEMON_ENV, "DBBASIC_FOLLOWER_KEY_FILE": KEY_FILE}
    primary.env["DBBASIC_REPLICATION_PEERS"] = f"http://repl-{cluster.run}-follower-server:8001"
    primary.up()
    follower = cluster.box("follower", {**follower_env, "DBBASIC_FOLLOWER_OF": url(primary)})
    third = cluster.box("third", {**follower_env, "DBBASIC_FOLLOWER_OF": url(primary)})
    for box in (follower, third):
        box.up(daemon=False)
    for box in (primary, follower, third):
        result = box.inbox("install", {"package": "repl_fixture", "root": "/harness/packages"})
        if not result.get("ok"):
            raise AssertionError(f"install on {box.name}: {result}")
    follower_key = _give_key(primary, follower, FOLLOWED)
    _give_key(primary, third, FOLLOWED)
    # P's probe asks F (a follower now: no fence) with a key F issued.
    _give_key(follower, primary, ["repl_notes"], path=PEER_KEY_FILE)
    for box in (follower, third):
        box.start_daemon(DAEMON_ARGS)

    # S9's setup: a token issued, rotated, another issued and revoked.
    tokens = "/admin/device-tokens"
    issued = _http(primary, [
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["POST", tokens, {"name": "home.example.org"}, [201]],
        ["POST", tokens, {"name": "office.example.org"}, [201]],
        ["DELETE", tokens + "/office.example.org", None, [200]],
    ], "tokens")["issued"]
    rotated_out, active, revoked = issued
    _writes(primary, "before-", 20)
    for box in (follower, third):
        problem, _took = _wait_converged(primary, box)
        if problem:
            raise AssertionError(f"{box.name} before the failover: {problem}")
    if _role(primary)["role"] != "primary":
        raise AssertionError("the probe of a follower fenced the primary")

    # F's key is revoked on P: 401, F says unauthorized and keeps its data.
    revoke = primary.inbox("revoke_key", {"key_id": follower_key})
    if not revoke.get("ok"):
        raise AssertionError(f"revoke F's key: {revoke}")
    answer = follower.inbox("key_call", {"path": "/replication/changes?after=0"})
    status, _took = _wait_state(follower, {"unauthorized"})
    kept = _missing(follower, [f"before-{n}" for n in range(20)])
    rows["S9a"] = (answer.get("status") == 401 and status.get("state") == "unauthorized"
                   and not kept, f"revoked drk_ key {answer.get('status')}, follower "
                   f"{status.get('state')}, missing {kept}")

    # The tail: TAIL writes only P (and T) hold. Then P dies.
    head_before = _role(primary)["head"]
    tail_ids = [f"tail-{n}" for n in range(TAIL)]
    _http(primary, _notes("tail-", TAIL), "tail writes")
    head_after = _role(primary)["head"]
    tail_seqs = list(range(head_before + 1, head_after + 1))
    tail_lines = primary.inbox("journal_lines", {"seqs": tail_seqs})["lines"]
    problem, _took = _wait_converged(primary, third)
    if problem:
        raise AssertionError(f"third before the failover: {problem}")
    third_before = third.inbox("status", {})
    old_epoch = _role(primary)["epoch"]
    _kill(primary)

    # S6: promote F; the operator unsets the follower settings and restarts it.
    promoted = follower.inbox("promote", {})
    if not promoted.get("ok"):
        raise AssertionError(f"promote: {promoted}")
    follower.recreate({"DBBASIC_FOLLOWER_OF": None, "DBBASIC_FOLLOWER_KEY_FILE": None},
                      daemon_args=DAEMON_ARGS)
    new_role = _role(follower)
    after = _http(follower, _notes("new-", 5), "writes on the new primary")
    not_there = _missing(follower, tail_ids)
    rows["S6"] = (new_role["role"] == "primary" and new_role["epoch"] == old_epoch + 1
                  and len(not_there) == TAIL and len(after["answers"]) == 5,
                  f"epoch {old_epoch} -> {new_role['epoch']}, promoted after seq "
                  f"{promoted.get('started_after_seq')}; 5 writes 201 on the new primary; "
                  f"{len(not_there)}/{TAIL} tail writes absent from it")

    # S9: tokens on the new primary.
    probes = follower.inbox("token_probe", {"tokens": [rotated_out, revoked, active]})
    statuses = probes.get("statuses")
    rows["S9"] = (statuses == [401, 401, 200] and rows["S9a"][0],
                  f"rotated-out, revoked, active tokens on the new primary: {statuses}; "
                  + rows["S9a"][1])

    # S7: P comes back (same settings, as after a power cut).
    start = time.time()
    primary.cluster.sh("start", primary.server)
    primary.start_daemon()
    state = {}
    while time.time() - start < 30:
        state = primary.inbox("role", {})
        if state.get("role") == "fenced":
            break
        time.sleep(0.2)
    fenced_after = time.time() - start
    refused = primary.inbox("http", {"requests": _notes("late-", 2, ok=409) + [
        ["POST", "/admin/device-tokens", {"name": "late.example.org"}, [409]]]})
    aside = primary.inbox("set_aside", {})
    summary = aside.get("summary") or {}
    exact = (summary.get("seqs") == tail_seqs and summary.get("exact") is True
             and aside.get("lines") == tail_lines)
    rejoined = primary.inbox("rejoin", {"primary": url(follower)})
    _give_key(follower, primary, FOLLOWED, path=KEY_FILE)
    primary.recreate({**FOLLOWER_DAEMON_ENV, "DBBASIC_FOLLOWER_OF": url(follower),
                      "DBBASIC_FOLLOWER_KEY_FILE": KEY_FILE,
                      "DBBASIC_REPLICATION_PEERS": None,
                      "DBBASIC_REPLICATION_PEER_KEY_FILE": None}, daemon_args=DAEMON_ARGS)
    problem, took = _wait_converged(follower, primary)
    gone = _missing(primary, tail_ids)
    rows["S7"] = (state.get("role") == "fenced" and fenced_after <= 5 and refused.get("ok")
                  and exact and rejoined.get("ok") and not problem and len(gone) == TAIL,
                  f"fenced {fenced_after:.1f}s after its start; writes 409; set-aside "
                  f"{summary.get('count')} entries = seqs {tail_seqs[0]}-{tail_seqs[-1]} "
                  f"byte for byte: {exact}; rejoined and converged in {took:.1f}s "
                  f"({problem or 'ok'}); tail absent after: {len(gone)}/{TAIL}")

    # S8: T, which pulled the tail, is repointed at the new primary.
    had_tail = not _missing(third, tail_ids)
    repointed = third.inbox("rejoin", {"primary": url(follower)})
    _give_key(follower, third, FOLLOWED, path=KEY_FILE)
    third.recreate({"DBBASIC_FOLLOWER_OF": url(follower)}, daemon_args=DAEMON_ARGS)
    problem, took = _wait_converged(follower, third)
    status = third.inbox("status", {})
    gone = _missing(third, tail_ids)
    # The repoint keeps T's old position, so the only way to a reseed is
    # the new primary's 410 for it.
    rows["S8"] = (had_tail and repointed.get("ok") and not problem
                  and status.get("reseeds", 0) > third_before.get("reseeds", 0)
                  and status.get("epoch") == new_role["epoch"] and len(gone) == TAIL,
                  f"held the tail before: {had_tail}; after the repoint (410, then a reseed): "
                  f"reseeds {third_before.get('reseeds')} -> {status.get('reseeds')}, epoch "
                  f"{status.get('epoch')}, converged in {took:.1f}s ({problem or 'ok'}); tail "
                  f"absent: {len(gone)}/{TAIL}")
    return rows


def _story_row(name: str) -> Callable[[Cluster], tuple[bool, str]]:
    def run(cluster: Cluster) -> tuple[bool, str]:
        if not _STORY:
            try:
                _STORY.update(_story(cluster))
            except Exception as exc:  # noqa: BLE001 - every row of the story fails with it
                _STORY.update({row: (False, f"{type(exc).__name__}: {exc}")
                               for row in ("S6", "S7", "S8", "S9")})
                raise
            ok, detail = _STORY[name]
            return ok, detail
        ok, detail = _STORY[name]
        return ok, detail + " (told in the first story row's cluster)"
    run.__doc__ = f"{name}: one row of the S6-S9 failover story."
    return run


S11_FOLLOWED = ["repl_notes", "repl_reactions", "email_outbox"]
S11_ENV = {"DBBASIC_ENABLE_CHANGE_DISPATCH": "true", "DBBASIC_SMTP_MODE": "log",
           "DBBASIC_SMTP_LOG_PATH": "/data/state/logs/mail.tsv",
           # Room to send all 200 at once: a message the old primary had not
           # sent yet is the new primary's to send, which is right but not
           # what this row measures.
           "DBBASIC_SMTP_RATE_LIMIT_PER_MINUTE": "100000", "DBBASIC_SMTP_BATCH_SIZE": "200"}
APP_PACKAGES = "/opt/dbbasic-object-server/packages"


def _reactions(box) -> dict:
    result = box.inbox("reactions", {})
    if not result.get("ok"):
        raise AssertionError(f"reactions on {box.name}: {result}")
    return result


def _wait_reactions(box, rows: int, mails: int, seconds: float = 60) -> dict:
    """Until ``rows`` reactions, ``mails`` log lines and every outbox row
    marked sent (the mark is what a follower copies)."""
    start = time.time()
    seen = _reactions(box)
    while ((seen["rows"] < rows or len(seen["mail_lines"]) < mails
            or seen["outbox"].get("sent", 0) < mails)
           and time.time() - start < seconds):
        time.sleep(0.5)
        seen = _reactions(box)
    return seen


def s11(cluster: Cluster) -> tuple[bool, str]:
    """200 writes to a collection with a record handler that writes a row
    and queues an email; promote. Each write's handler ran once in total."""
    primary, follower = _pair(cluster, S11_ENV, followed=S11_FOLLOWED, follower_env=S11_ENV,
                              packages=(("app-email", APP_PACKAGES),))
    problem, _took = _wait_converged(primary, follower, streams=S11_FOLLOWED)
    if problem:
        return False, f"first seed: {problem}"
    for start in range(0, 200, 100):
        _http(primary, [["POST", RECORDS % "repl_notes", {"id": f"pre-{n}", "title": "t"}, [201]]
                        for n in range(start, start + 100)], "writes")
    seen = _wait_reactions(primary, 200, 200)
    if seen["rows"] != 200 or seen["twice"]:
        return False, f"on the primary: {seen['rows']} reactions, twice {seen['twice']}"
    problem, _took = _wait_converged(primary, follower, 60, streams=S11_FOLLOWED)
    if problem:
        return False, f"before the promotion: {problem}"
    copy = _reactions(follower)
    ran_on_follower = {box: n for box, n in copy["by_box"].items() if box != primary.daemon}
    if copy["mail_lines"] or ran_on_follower:
        return False, (f"the follower reacted before promotion: mail {len(copy['mail_lines'])}, "
                       f"rows by {ran_on_follower}")
    primary.cluster.sh("stop", "-t", "5", primary.daemon)
    primary.stop()
    promoted = follower.inbox("promote", {})
    if not promoted.get("ok"):
        return False, f"promote: {promoted}"
    follower.recreate({"DBBASIC_FOLLOWER_OF": None, "DBBASIC_FOLLOWER_KEY_FILE": None},
                      daemon_args=DAEMON_ARGS)
    time.sleep(3)  # six polls at 0.5 s: more than the first three passes
    quiet = _reactions(follower)
    if quiet["rows"] != 200 or quiet["mail_lines"]:
        return False, (f"the new primary's first passes reacted to old changes: rows "
                       f"{quiet['rows']}, mail {len(quiet['mail_lines'])}")
    _http(follower, [["POST", RECORDS % "repl_notes", {"id": f"post-{n}", "title": "t"}, [201]]
                     for n in range(5)], "writes on the new primary")
    # The handlers run at once; mail waits for the operator's release.
    handled = _wait_reactions(follower, 205, 0)
    time.sleep(2)
    held = _reactions(follower)
    if handled["rows"] != 205 or held["mail_lines"]:
        return False, (f"before the release: rows {handled['rows']}, mail "
                       f"{len(held['mail_lines'])} (mail must wait for release-reactions)")
    released = follower.inbox("release", {})
    if not released.get("ok"):
        return False, f"release-reactions: {released}"
    after = _wait_reactions(follower, 205, 5)
    old_mail = [line for line in after["mail_lines"] if "pre-" in line]
    ok = (after["rows"] == 205 and after["sources"] == 205 and not after["twice"]
          and len(after["mail_lines"]) == 5 and not old_mail)
    return ok, (f"200 before (all on the old primary, mail 200 there, none on the follower); "
                f"after promotion: no reaction for 3 s; the 5 new writes' handlers ran, their "
                f"mail held until release-reactions, then: rows {after['rows']} over "
                f"{after['sources']} sources, twice {after['twice']}, mail "
                f"{len(after['mail_lines'])} (old {len(old_mail)})")


SCENARIOS: dict[str, Callable[[Cluster], tuple[bool, str]]] = {
    "H0": h0, "S1": s1, "S2": s2, "S3": s3, "S4": s4, "S5": s5,
    "S6": _story_row("S6"), "S7": _story_row("S7"), "S8": _story_row("S8"),
    "S9": _story_row("S9"), "S10": s10, "S11": s11, "S12": s12}
