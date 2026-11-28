#!/usr/bin/env python3
"""Experiment: why does an HTTP create get slower as writes accumulate, and
what would each candidate fix buy?

Drives object_server.app in-process (no sockets) with POST creates against a
seeded 10k-row append collection, to steady state (the events log reaches its
1000-row cap), then times more creates. Variants are applied by monkeypatching
THIS process only -- the server's source is not edited:

  original        as shipped
  +coerce         object_state._coerce_value returns early for strings that
                  start with { [ or " (JSON), which can never be an int/float,
                  skipping two guaranteed exceptions per row. Exact semantics.
  +tail-lookup    _record_change_for_publish finds the newest change for the
                  record by reading the change log from its END instead of
                  parsing every line. Exact semantics for limit=1.
  +memo-json      ESTIMATE of caching parsed event rows: lru_cache around
                  object_events._load_json_object (callers share the dict, so
                  this bounds what caching could buy, it is not a drop-in).

  python experiments/publish_path.py [--warm 1300] [--measure 200]
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
BODY = json.dumps({"title": "t", "qty": "1", "status": "open", "owner": "o", "note": "n"}).encode()


def setup() -> Path:
    tmp = Path(tempfile.mkdtemp())
    subprocess.run([sys.executable, str(HERE.parent / "seed_tsv.py"), str(tmp / "data"), str(tmp / "urls"),
                    "http://x", "10000"], check=True)
    (tmp / "objects").mkdir()
    os.environ.update(DBBASIC_OBJECTS_DIR=str(tmp / "objects"), DBBASIC_DATA_DIR=str(tmp / "data"),
                      DBBASIC_ADMIN_TOKEN="benchtoken", DBBASIC_COOKIE_SECURE="false")
    return tmp


def tail_lookup(object_record_changes, json_mod):
    """Newest change for (collection, record_id), reading the log backwards."""
    def latest(collection: str, record_id: str, base_dir):
        path = object_record_changes.record_changes_file(collection, base_dir=base_dir)
        if not path.exists():
            return None
        # Cheap raw-bytes prefilter, only when it is certain to be sound: a plain
        # ASCII id with nothing JSON would escape appears verbatim in its line.
        # Anything else is checked by parsing every line (still newest-first).
        needle = record_id.encode() if (record_id.isascii() and '"' not in record_id
                                        and "\\" not in record_id) else None
        with object_record_changes._file_lock(path), path.open("rb") as handle:
            handle.seek(0, 2)
            pos, chunk, buf = handle.tell(), 65536, b""
            while pos > 0:
                step = min(chunk, pos)
                pos -= step
                handle.seek(pos)
                buf = handle.read(step) + buf
                lines = buf.split(b"\n")
                buf = lines[0] if pos > 0 else b""          # first piece may be partial
                for raw in reversed(lines[1:] if pos > 0 else lines):
                    if not raw.strip() or (needle is not None and needle not in raw):
                        continue
                    try:
                        entry = json_mod.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get("record_id") == record_id:
                        return entry
        return None
    return latest


async def drive(app, n: int) -> list[float]:
    times = []
    for _ in range(n):
        done = False

        async def receive():
            nonlocal done
            if not done:
                done = True
                return {"type": "http.request", "body": BODY, "more_body": False}
            await asyncio.sleep(3600)

        async def send(_m): pass
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/collections/bench_log/records", "raw_path": b"/collections/bench_log/records",
                 "query_string": b"", "root_path": "", "server": ("127.0.0.1", 1), "client": ("127.0.0.1", 5555),
                 "headers": [(b"authorization", b"Token benchtoken"), (b"content-type", b"application/json"),
                             (b"host", b"x"), (b"content-length", str(len(BODY)).encode())]}
        t = time.perf_counter()
        await app(scope, receive, send)
        times.append((time.perf_counter() - t) * 1000)
    return times


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--warm", type=int, default=1300)
    ap.add_argument("--measure", type=int, default=200)
    args = ap.parse_args()
    variant = os.environ.get("VARIANT")
    if variant is None:   # parent: run each variant in a fresh process so state never leaks between them
        print(f"{'variant':<34} {'median ms/create':>17} {'p95':>8}  {'vs original':>11}")
        base = None
        for v in ("original", "+coerce", "+coerce +tail-lookup", "+coerce +tail-lookup +memo-json"):
            out = subprocess.run([sys.executable, __file__, "--warm", str(args.warm), "--measure", str(args.measure)],
                                 env={**os.environ, "VARIANT": v}, capture_output=True, text=True)
            if out.returncode:
                print(out.stderr[-600:]); return 1
            med, p95 = (float(x) for x in out.stdout.split())
            base = base or med
            print(f"{v:<34} {med:>17.2f} {p95:>8.2f}  {base / med:>10.1f}x", flush=True)
        return 0

    setup()
    sys.path.insert(0, str(REPO))
    import object_events, object_record_changes, object_server, object_state
    if "+coerce" in variant:
        orig = object_state._coerce_value
        def coerce(value):
            if value[:1] in ('{', '[', '"'):
                return value
            return orig(value)
        object_state._coerce_value = coerce
    if "+tail-lookup" in variant:
        latest = tail_lookup(object_record_changes, json)
        def record_change_for_publish(collection, record_id):
            try:
                return latest(collection, record_id, object_server._data_dir())
            except (OSError, ValueError):
                return None
        object_server._record_change_for_publish = record_change_for_publish
    if "+memo-json" in variant:
        object_events._load_json_object = functools.lru_cache(maxsize=8192)(object_events._load_json_object)

    async def go():
        await drive(object_server.app, args.warm)
        t = await drive(object_server.app, args.measure)
        t.sort()
        print(statistics.median(t), t[int(len(t) * 0.95) - 1])
    asyncio.run(go())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
