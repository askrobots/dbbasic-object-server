"""Runs INSIDE a box's container: `docker exec -i -u dbbasic <box> python - <command> <json>`
with this file on stdin. The working directory is the server checkout, so the
server's own modules import. Standard library only. Prints one JSON object
(the result) as its last line; exits non-zero when the command failed.

Commands (the JSON argument is the command's parameters):

  health        {"timeout": s}           wait until GET /health answers 200
  http          {"requests": [[method, path, body, [ok statuses]], ...]}
  writers       {"threads", "ops", "collection"}  concurrent create+update over HTTP
  install       {"package", "root"}      object_packages.install_package, in this process
  recompute     {"collection"}           object_records.recompute_computed_fields
  rollup        {"definition": {...}}    object_rollups.compute_rollup
  import        {"collection", "rows"}   object_import.run_import from a JSON source
  prune         {"collection", "keep_newer_than"}
  sandbox       {"ids": [...]}           a user object writes through a system object
  snapshot      {"name", "streams"}      the streams and the journal head, taken exactly
                                         (every stream's lock, then the journal's)
  tally         {}                       count journal entries by kind/stream since the
                                         last tally (entries pruned before it are "missed")
  check         {"streams": [...]}       journal chain over the kept range; replay from
                                         every snapshot still in it; read_after says
                                         "gone" for every snapshot pruned past
  issue_key     {"collections"}          POST /admin/replication/keys; the key (primary)
  write_key     {"path"}                 move the key from ``path`` (written owner-only
                                         through stdin, never argv) to DBBASIC_FOLLOWER_KEY_FILE
  pull          {"max": n}               object_replication.pull_once until caught up (follower)
  digests       {"streams"}              each stream's digest as stored, and the journal head
  status        {}                       object_replication.follower_status (follower)
  changelog     {"collection"}           the collection's change-log lines
  contents      {"acked", "issued"}      nothing pruned: every write path's entries are
                                         in the journal with the right contents (ids,
                                         actions, values), and no raw token is
  acked         {"path"}                 the ops a writers run with "log" saw acknowledged
  present       {"collection", "ids"}    which of ``ids`` are missing from the collection
  follower      {}                       follower.json as stored (the follower)
  hand_edit     {"collection", "id", "field", "value"}  a direct edit of the records
                                         file (no write path), as a person with an editor
  row           {"collection", "id"}     one stored row, or null
  ops           {"kind"}                 the ops log's events of that kind
  attention     {}                       the attention_counts rows
  add_schema    {"path", "collection"}   install one schema file (app-nav's attention_counts)
  alter_schema  {"collection", "field"}  add a field to a collection's schema here; answers
                                         the schema before, for restore_schema
  restore_schema {"collection", "schema"}
  reseed        {}                       object_replication.request_reseed (the follower)
  key_call      {"path"}                 GET <primary><path> with this follower's own key
                                         (read from its file; never argv): the status
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

TOKEN = os.environ.get("DBBASIC_ADMIN_TOKEN", "")
DATA = Path(os.environ.get("DBBASIC_DATA_DIR", "/data/state"))


def call(method, path, body=None, timeout=60):
    conn = http.client.HTTPConnection("127.0.0.1", 8001, timeout=timeout)
    headers = {"Authorization": "Token " + TOKEN}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {"raw": raw[:300].decode("utf-8", "replace")}
    return response.status, parsed


def cmd_health(args):
    deadline = time.time() + float(args.get("timeout", 60))
    last = None
    while time.time() < deadline:
        try:
            status, _body = call("GET", "/health", timeout=5)
            if status == 200:
                return {"ok": True}
            last = status
        except OSError as exc:
            last = str(exc)
        time.sleep(0.25)
    return {"ok": False, "error": "server not healthy: %s" % last}


def cmd_http(args):
    failures = []
    answers = []
    issued = []  # raw device tokens, so `contents` can prove none reached the journal
    for method, path, body, ok in args["requests"]:
        status, parsed = call(method, path, body)
        answers.append([method, path, status])
        if status not in ok:
            failures.append([method, path, status, parsed])
        token = parsed.get("token") if isinstance(parsed, dict) else None
        if isinstance(token, str) and token:
            issued.append(token)
    return {"ok": not failures, "answers": answers, "failures": failures[:10], "issued": issued}


def cmd_writers(args):
    threads, ops, collection = int(args["threads"]), int(args["ops"]), args["collection"]
    failures = []
    acked = []
    lock = threading.Lock()
    # "log": every acknowledged op is appended (and flushed) as it is acked,
    # so a run cut short by a kill -9 of this container still says which
    # writes the server acknowledged.
    log = open(args["log"], "a", encoding="utf-8") if args.get("log") else None

    def work(n):
        for i in range(ops):
            record_id = "w%d-%d" % (n, i)
            base = "/admin/collections/%s/records" % collection
            for method, path, body in (
                ("POST", base, {"id": record_id, "title": "t%d" % i, "writer": str(n)}),
                ("PUT", "%s/%s" % (base, record_id), {"body": "updated by %d" % n}),
            ):
                try:
                    status, parsed = call(method, path, body)
                except OSError as exc:
                    status, parsed = 0, {"error": str(exc)}
                with lock:
                    if status in (200, 201):
                        acked.append([method, record_id])
                        if log is not None:
                            log.write(json.dumps([method, record_id]) + "\n")
                            log.flush()
                    else:
                        failures.append([method, record_id, status, parsed])

    workers = [threading.Thread(target=work, args=(n,)) for n in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    return {"ok": not failures, "acked": len(acked), "acked_ops": acked,
            "failures": failures[:10]}


def cmd_install(args):
    import object_namespace
    import object_packages

    roots = object_namespace.get_object_roots()
    result = object_packages.install_package(args["package"], root=args["root"], base_dir=DATA,
                                             object_roots=roots)
    return {"ok": True, "seed": [entry.get("status") for entry in result.get("seed", [])]}


def cmd_recompute(args):
    import object_records

    result = object_records.recompute_computed_fields(args["collection"], base_dir=DATA)
    return {"ok": True, "result": result}


def cmd_rollup(args):
    import object_rollups

    result = object_rollups.compute_rollup(args["definition"], base_dir=DATA)
    return {"ok": True, "result": result}


def cmd_import(args):
    import object_import

    work = Path(tempfile.mkdtemp(prefix="repl-import-"))
    (work / "rows.json").write_text(json.dumps(args["rows"]))
    mapping = {name: name for name in args["rows"][0]}
    (work / "run.json").write_text(json.dumps({
        "order": [args["collection"]],
        "collections": {args["collection"]: {"input": "rows.json", "mapping": mapping}},
    }))
    plan = object_import.load_plan(work / "run.json")
    reports = object_import.run_import(plan, base_dir=DATA, dry_run=False, actor="repl-harness",
                                       update_existing=True)
    summary = [getattr(report, "__dict__", str(report)) for report in reports]
    errors = [r for r in summary if isinstance(r, dict) and r.get("errors")]
    return {"ok": not errors, "reports": json.loads(json.dumps(summary, default=str))}


def cmd_prune(args):
    import object_records

    result = object_records.prune_collection_records(
        args["collection"], keep_newer_than=args["keep_newer_than"], base_dir=DATA)
    return {"ok": result.get("removed", 0) > 0, "result": result}


USER_OBJECT = '''
def POST(request):
    loaded = _runtime.load_object("repl_writer")
    return loaded.execute("POST", {"id": request.get("id")})
'''


def cmd_sandbox(args):
    status, created = call("POST", "/objects", {"object_id": "u_1_repl_user", "code": USER_OBJECT,
                                                "author": "repl-harness", "message": "harness"})
    if status not in (200, 201, 409):
        return {"ok": False, "error": "create user object", "status": status, "body": created}
    answers = []
    for record_id in args["ids"]:
        status, body = call("POST", "/objects/u_1_repl_user", {"id": record_id})
        answers.append([record_id, status, body])
    ok = all(status in (200, 201) for _id, status, _b in answers)
    return {"ok": ok, "answers": answers[:5]}


SNAPSHOTS = Path("/tmp/repl-snapshots")
TALLY = Path("/tmp/repl-tally.json")


def _hold_streams(streams, stack):
    """Every stream's own lock, in a fixed order (records locks, then the
    token store's); the journal lock may be taken after these."""
    import object_device_tokens
    import object_records

    for name in sorted(s for s in streams if not s.startswith("@")):
        path = object_records.collection_records_file(name, base_dir=DATA)
        stack.enter_context(object_records._records_file_lock(path))
    if "@device_tokens" in streams:
        stack.enter_context(object_device_tokens._write_lock(
            object_device_tokens.device_tokens_path(DATA)))


def cmd_snapshot(args):
    import contextlib
    import shutil

    import object_replication_journal as journal

    where = SNAPSHOTS / args["name"]
    shutil.rmtree(where, ignore_errors=True)
    where.mkdir(parents=True)
    with contextlib.ExitStack() as stack:
        _hold_streams(args["streams"], stack)
        head = journal.head(DATA)
        state = journal.read_state(DATA) or {"epoch": 1}
        if (DATA / "collections").is_dir():
            for name in args["streams"]:
                source = DATA / "collections" / name
                if source.is_dir():
                    shutil.copytree(source, where / "collections" / name)
        tokens = DATA / "identity" / "device_tokens.tsv"
        if tokens.exists():
            (where / "identity").mkdir()
            shutil.copy2(tokens, where / "identity" / "device_tokens.tsv")
    meta = {"seq": head["seq"], "hash": head["hash"], "epoch": state["epoch"]}
    (where / "meta.json").write_text(json.dumps(meta))
    return {"ok": True, **meta}


def cmd_tally(args):
    import object_replication_journal as journal

    tally = json.loads(TALLY.read_text()) if TALLY.exists() else {"seq": 0, "kinds": {},
                                                                    "missed": 0}
    last = tally["seq"]
    for _line, entry in journal.read_entries(DATA):
        if entry["seq"] <= last:
            continue
        if entry["seq"] != last + 1:
            tally["missed"] += entry["seq"] - last - 1
        key = "%s/%s" % (entry["kind"], entry["stream"])
        tally["kinds"][key] = tally["kinds"].get(key, 0) + 1
        last = entry["seq"]
    tally["seq"] = last
    TALLY.write_text(json.dumps(tally))
    return {"ok": True, **tally}


def cmd_check(args):
    import contextlib
    import shutil

    import object_replication_journal as journal

    streams = args["streams"]
    copy = Path(tempfile.mkdtemp(prefix="repl-journal-")) / "data"
    live = {}
    with contextlib.ExitStack() as stack:
        _hold_streams(streams, stack)
        with journal._journal_lock(DATA):
            shutil.copytree(DATA / "replication", copy / "replication",
                            ignore=shutil.ignore_patterns("*.lock"))
        for name in streams:
            live[name] = journal.stream_digest(DATA, name)
    chain = journal.verify_chain(copy)
    bounds = journal.bounds(copy)
    seqs = [entry["seq"] for _line, entry in journal.read_entries(copy)]
    gapless = seqs == list(range(bounds["oldest_seq"], bounds["head_seq"] + 1))
    kept, gone, mismatched, errors = [], [], [], []
    snapshots = sorted(SNAPSHOTS.iterdir()) if SNAPSHOTS.exists() else []
    if bounds["oldest_seq"] == 1:
        snapshots.append(None)  # nothing pruned: from empty too
    for snap in snapshots:
        if snap is None:
            name, meta, start = "empty", {"seq": 0, "hash": "", "epoch": 1}, None
        else:
            name, meta, start = snap.name, json.loads((snap / "meta.json").read_text()), snap
        if meta["seq"] >= bounds["oldest_seq"] - 1:
            target = Path(tempfile.mkdtemp(prefix="repl-replay-")) / "data"
            try:
                journal.replay_into(copy, target, after_seq=meta["seq"], start_dir=start)
            except Exception as exc:  # noqa: BLE001 - reported
                errors.append([name, "%s: %s" % (type(exc).__name__, exc)])
                continue
            bad = [s for s in streams if journal.stream_digest(target, s) != live[s]]
            (mismatched.extend("%s:%s" % (name, s) for s in bad))
            kept.append([name, meta["seq"]])
        else:
            answer = journal.read_after(DATA, meta["seq"], meta["epoch"], meta["hash"])
            if answer["status"] != "gone":
                errors.append([name, "read_after said %s for a pruned cursor" % answer["status"]])
            gone.append([name, meta["seq"]])
    empty = [s for s in streams if live[s]["count"] == 0]
    ok = (not mismatched and not errors and gapless and not empty and kept)
    return {"ok": bool(ok), "chain": chain, "bounds": bounds, "gapless": gapless,
            "kept": kept, "gone": gone, "mismatched": mismatched, "errors": errors[:5],
            "empty": empty, "counts": {s: d["count"] for s, d in live.items()}}


def _net(entries, stream):
    """Per record id, the entries of ``stream`` that stand: batches that a
    compensation undid are dropped with it."""
    undone = set()
    for entry in entries:
        if entry["stream"] == stream and entry["body"].get("compensates"):
            undone.add(entry["body"]["compensates"])
    import object_replication_journal as journal

    kept = []
    for entry in entries:
        if entry["stream"] != stream or entry["body"].get("compensates"):
            continue
        first, _last = journal.batch_span(entry)
        if entry["seq"] not in undone and first not in undone:
            kept.append(entry)
    return kept


def _actions(entries, stream):
    out = {}
    for entry in _net(entries, stream):
        body = entry["body"]
        if entry["kind"] == "record":
            out.setdefault(body["id"], []).append(
                (body["action"], body.get("after") or {}))
        elif entry["kind"] == "prune":
            for record_id, _rev in body.get("removed") or []:
                out.setdefault(record_id, []).append(("prune", {}))
    return out


def cmd_contents(args):
    """With nothing pruned, check what each write path journalled, entry by
    entry, against what the driver did and what the files hold."""
    import object_records
    import object_replication_journal as journal

    problems = []

    def need(condition, what):
        if not condition:
            problems.append(what)

    bounds = journal.bounds(DATA)
    need(bounds["oldest_seq"] == 1, "something was pruned: %s" % bounds)
    entries = [entry for _line, entry in journal.read_entries(DATA)]
    need([e["seq"] for e in entries] == list(range(1, bounds["head_seq"] + 1)), "not gapless")
    notes = _actions(entries, "repl_notes")
    # HTTP rows 1-3.
    need([a for a, _ in notes.get("n1", [])][:2] == ["create", "update"], "n1: %s" % notes.get("n1"))
    need(any(after.get("body") == "edited" for _a, after in notes.get("n1", [])), "n1 edit body")
    need([a for a, _ in notes.get("n2", [])] == ["create", "delete"], "n2: %s" % notes.get("n2"))
    # Every acked concurrent write, once each.
    for method, record_id in args["acked"]:
        want = {"POST": "create", "PUT": "update"}[method]
        got = [a for a, _ in notes.get(record_id, [])]
        need(got.count(want) == 1, "writer %s %s journalled as %s" % (method, record_id, got))
    # The sandboxed object's writes.
    for record_id in ("sb1", "sb2"):
        got = notes.get(record_id, [])
        need(len(got) == 1 and got[0][0] == "create" and got[0][1].get("writer") == "sandbox",
             "sandbox %s: %s" % (record_id, got))
    tags = _actions(entries, "repl_tags")
    need([a for a, _ in tags.get("t1", [])] == ["create"], "t1: %s" % tags.get("t1"))
    need("t2" not in tags, "the refused duplicate t2 was journalled: %s" % tags.get("t2"))
    lines = _actions(entries, "repl_lines")
    need(sorted(lines) == ["l%d" % n for n in range(6)], "lines: %s" % sorted(lines))
    need(any(after.get("amount_cents") == "999" for _a, after in lines.get("l0", [])), "l0 999")
    need([a for a, _ in lines.get("l1", [])][-1:] == ["delete"], "l1: %s" % lines.get("l1"))
    # Seed (row 10): one create per seed row, with its values.
    seeded = _actions(entries, "repl_seeded")
    need(sorted(seeded) == ["s1", "s2", "s3"], "seeded: %s" % sorted(seeded))
    need(seeded.get("s1", [("", {})])[0][1].get("name") == "First seeded row", "s1 values")
    # Import (row 7): creates, then an update of m0.
    imported = _actions(entries, "repl_imported")
    need(sorted(imported) == ["m%d" % n for n in range(5)], "imported: %s" % sorted(imported))
    need([a for a, _ in imported.get("m0", [])] == ["create", "update"]
         and imported["m0"][-1][1].get("name") == "imported again", "m0: %s" % imported.get("m0"))
    # Retention prune (row 8): the ids it removed are exactly the events gone.
    events = _actions(entries, "repl_events")
    removed = sorted(i for i, acts in events.items() if ("prune", {}) in acts)
    need(removed, "the retention prune journalled no removed ids")
    for record_id in ["e%d" % n for n in range(12)]:
        try:
            live = object_records.get_collection_record("repl_events", record_id, base_dir=DATA)
        except object_records.RecordNotFoundError:
            live = None
        need((live is None) == (record_id in removed),
             "%s: live=%s, removed=%s" % (record_id, live is not None, record_id in removed))
    # Rollups (row 6) and recompute (row 5): one total per invoice.
    totals = _actions(entries, "repl_line_totals")
    need(len(totals) == 2, "line totals: %s" % sorted(totals))
    # Device tokens (rows 13-14): names, a rotation, a revocation; no secret.
    rows = [e["body"] for e in _net(entries, "@device_tokens")]
    names = sorted({(b.get("row") or b.get("before") or {}).get("name") for b in rows})
    need(names == ["home.example.org", "office.example.org", "spare.example.org"],
         "token names: %s" % names)
    need(any((b.get("row") or {}).get("name") == "office.example.org"
             and (b.get("row") or {}).get("revoked_at") for b in rows), "office not revoked")
    need(all("last_used_at" not in (b.get("row") or {}) for b in rows), "last_used_at journalled")
    raw = b"".join(p.read_bytes() for p in sorted(journal.journal_dir(DATA).iterdir())
                   if p.suffix == ".jsonl")
    need(len(args["issued"]) == 4, "expected 4 issued tokens, got %d" % len(args["issued"]))
    leaked = [t[:6] for t in args["issued"] if t.encode("utf-8") in raw]
    need(not leaked, "raw tokens in the journal: %s" % leaked)
    return {"ok": not problems, "problems": problems[:20], "entries": len(entries),
            "acked": len(args["acked"]), "removed": removed}


def cmd_issue_key(args):
    status, body = call("POST", "/admin/replication/keys",
                        {"name": "harness-follower", "collections": args["collections"]})
    if status != 201:
        return {"ok": False, "status": status, "body": body}
    return {"ok": True, "key": body["key"], "key_id": body["key_id"]}


def cmd_write_key(args):
    import object_replication

    source = args["path"]
    try:
        with open(source, encoding="ascii") as handle:
            key = handle.read().strip()
    finally:
        if os.path.exists(source):
            os.unlink(source)
    object_replication.write_key_file(os.environ[object_replication.FOLLOWER_KEY_FILE_ENV], key)
    return {"ok": True}


def cmd_pull(args):
    """Step pull_once until it says there is nothing more (or ``max`` pulls).
    Returns every summary and the follower status after."""
    import object_replication

    summaries = []
    for _n in range(int(args.get("max", 20))):
        summary = object_replication.pull_once(DATA, force=True)
        summaries.append(summary)
        if summary["state"] != "ok" or summary["applied"] == 0:
            break
    status = object_replication.follower_status(DATA)
    return {"ok": True, "summaries": summaries, "status": status,
            "reseeded": sum(1 for s in summaries if s.get("reseeded"))}


def cmd_digests(args):
    import object_replication_journal as journal

    return {"ok": True, "head": journal.head_seq(DATA) if journal.journal_dir(DATA).is_dir()
            else 0, "digests": {name: journal.stream_digest(DATA, name)
                                 for name in args["streams"]}}


def cmd_status(args):
    import object_replication

    return {"ok": True, **object_replication.follower_status(DATA)}


def cmd_acked(args):
    path = Path(args["path"])
    lines = path.read_text().splitlines() if path.exists() else []
    return {"ok": True, "acked": [json.loads(line) for line in lines if line.strip()]}


def cmd_present(args):
    import object_records

    have = {row.get("id") for row in object_records.read_collection_records(
        args["collection"], base_dir=DATA)}
    missing = [record_id for record_id in args["ids"] if record_id not in have]
    return {"ok": not missing, "missing": missing[:20], "count": len(have)}


def cmd_follower(args):
    import object_replication

    return {"ok": True, "state": object_replication.read_follower_state(DATA)}


def cmd_hand_edit(args):
    path = DATA / "collections" / args["collection"] / "records.tsv"
    lines = path.read_text(encoding="utf-8").split("\n")
    header = lines[0].split("\t")
    column = header.index(args["field"])
    edited = 0
    for number, line in enumerate(lines[1:], start=1):
        cells = line.split("\t")
        if cells and cells[0] == args["id"]:
            cells[column] = args["value"]
            lines[number] = "\t".join(cells)
            edited += 1
    path.write_text("\n".join(lines), encoding="utf-8")
    return {"ok": edited == 1, "edited": edited}


def cmd_row(args):
    import object_records

    try:
        row = object_records.get_collection_record(args["collection"], args["id"], base_dir=DATA)
    except object_records.RecordNotFoundError:
        row = None
    return {"ok": True, "row": row}


def cmd_ops(args):
    import object_ops_log

    return {"ok": True, "events": object_ops_log.read_events(kind=args["kind"], base_dir=DATA,
                                                             limit=1000)}


def cmd_attention(args):
    import object_records

    try:
        rows = object_records.read_collection_records("attention_counts", base_dir=DATA)
    except Exception as exc:  # noqa: BLE001 - none yet
        return {"ok": True, "rows": [], "note": type(exc).__name__}
    return {"ok": True, "rows": rows}


def cmd_add_schema(args):
    import object_schemas

    payload = json.loads(Path(args["path"]).read_text())
    object_schemas.replace_schema(args["collection"], payload, base_dir=DATA)
    return {"ok": True}


def cmd_alter_schema(args):
    import object_schemas

    before = object_schemas.get_schema(args["collection"], base_dir=DATA)
    changed = json.loads(json.dumps(before))
    changed["fields"] = list(changed.get("fields") or []) + [
        {"name": args["field"], "type": "text"}]
    object_schemas.replace_schema(args["collection"], changed, base_dir=DATA)
    return {"ok": True, "before": before}


def cmd_restore_schema(args):
    import object_schemas

    object_schemas.replace_schema(args["collection"], args["schema"], base_dir=DATA)
    return {"ok": True}


def cmd_reseed(args):
    import object_replication

    # The daemon holds the pull lock while it pulls: busy means ask again.
    for _attempt in range(100):
        try:
            object_replication.request_reseed(DATA)
            return {"ok": True}
        except object_replication.FollowerBusyError:
            time.sleep(0.1)
    return {"ok": False, "error": "the pull lock stayed busy"}


def cmd_key_call(args):
    import urllib.error
    import urllib.request

    import object_replication

    settings = object_replication.follower_settings()
    key = object_replication.read_key(settings.key_file)
    request = urllib.request.Request(settings.primary + args["path"],
                                     headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return {"ok": True, "status": response.status}
    except urllib.error.HTTPError as exc:
        return {"ok": True, "status": exc.code}


def cmd_changelog(args):
    path = DATA / "record_changes" / args["collection"] / "changes.jsonl"
    return {"ok": True, "lines": path.read_text().splitlines() if path.exists() else []}


# --- phase 6: promotion, fencing, rejoin (S6-S9, S11) ------------------------------------------


def cmd_promote(args):
    """What the operator runs on the follower: object_replication promote."""
    import object_replication

    status = object_replication.follower_status(DATA)
    try:
        result = object_replication.promote(DATA, expected_epoch=int(status["epoch"]),
                                            primary_is_stopped=True,
                                            force=bool(args.get("force")))
    except object_replication.PromotionRefused as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
    return {"ok": True, **result}


def cmd_release(args):
    """The operator, after comparing queued mail: release-reactions."""
    import object_replication

    return {"ok": True, **object_replication.release_row_reactions(DATA)}


def cmd_rejoin(args):
    import object_replication

    try:
        result = object_replication.rejoin(DATA, args["primary"])
    except object_replication.PromotionRefused as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
    return {"ok": True, **result}


def cmd_role(args):
    import object_replication_journal as journal

    state = journal.read_state(DATA)
    return {"ok": True, "role": state.get("role"), "epoch": state.get("epoch"),
            "fenced_by": state.get("fenced_by"), "set_aside": state.get("set_aside"),
            "head": journal.head_seq(DATA) if journal.journal_dir(DATA).is_dir() else 0}


def cmd_journal_lines(args):
    """The raw journal lines of the given seqs, as stored."""
    import object_replication_journal as journal

    wanted = set(args["seqs"])
    lines = {entry["seq"]: line.decode("utf-8") for line, entry in journal.read_entries(DATA)
             if entry["seq"] in wanted}
    return {"ok": True, "lines": [lines.get(seq) for seq in args["seqs"]]}


def cmd_set_aside(args):
    import object_replication_journal as journal

    summary = journal.read_state(DATA).get("set_aside") or {}
    path = journal.replication_dir(DATA) / str(summary.get("file") or "-")
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else None
    return {"ok": True, "summary": summary, "lines": lines}


def cmd_token_probe(args):
    """GET /objects/repl_reader with each raw device token: their statuses."""
    statuses = []
    for raw in args["tokens"]:
        conn = http.client.HTTPConnection("127.0.0.1", 8001, timeout=30)
        try:
            conn.request("GET", "/objects/repl_reader", headers={"Authorization": "Bearer " + raw})
            response = conn.getresponse()
            response.read()
            statuses.append(response.status)
        finally:
            conn.close()
    return {"ok": True, "statuses": statuses}


def cmd_revoke_key(args):
    status, body = call("DELETE", "/admin/replication/keys/" + args["key_id"])
    return {"ok": status == 200, "status": status, "body": body}


def cmd_reactions(args):
    """repl_reactions rows per source record, and the SMTP log's lines."""
    import collections

    import object_records

    try:
        rows = object_records.read_collection_records("repl_reactions", base_dir=DATA)
    except Exception:  # noqa: BLE001 - none yet
        rows = []
    per = collections.Counter(row.get("source") for row in rows)
    log = Path(os.environ.get("DBBASIC_SMTP_LOG_PATH", "/nonexistent"))
    mail = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    try:
        outbox = object_records.read_collection_records("email_outbox", base_dir=DATA)
    except Exception:  # noqa: BLE001 - none yet
        outbox = []
    return {"ok": True, "rows": len(rows), "sources": len(per),
            "by_box": collections.Counter(row.get("box") for row in rows),
            "twice": sorted(k for k, v in per.items() if v > 1)[:10],
            "mail_lines": mail, "outbox": collections.Counter(r.get("status") for r in outbox)}


COMMANDS = {name[4:]: fn for name, fn in globals().items() if name.startswith("cmd_")}


def main():
    command = sys.argv[1]
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    try:
        result = COMMANDS[command](args)
    except Exception as exc:  # noqa: BLE001 - reported to the driver
        import traceback

        result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                  "traceback": traceback.format_exc()[-2000:]}
    print(json.dumps(result, default=str))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
