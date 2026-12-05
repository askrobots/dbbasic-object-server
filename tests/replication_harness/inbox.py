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
    for method, path, body, ok in args["requests"]:
        status, parsed = call(method, path, body)
        answers.append([method, path, status])
        if status not in ok:
            failures.append([method, path, status, parsed])
    return {"ok": not failures, "answers": answers, "failures": failures[:10]}


def cmd_writers(args):
    threads, ops, collection = int(args["threads"]), int(args["ops"]), args["collection"]
    failures = []
    acked = []
    lock = threading.Lock()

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
                    else:
                        failures.append([method, record_id, status, parsed])

    workers = [threading.Thread(target=work, args=(n,)) for n in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    return {"ok": not failures, "acked": len(acked), "failures": failures[:10]}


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
