#!/usr/bin/env python3
"""Storage micro-benchmark for dbbasic-object-server (stdlib only).

Calls object_records directly, in-process, against a throwaway data
directory -- no HTTP, no server -- so a storage change (for example a Rust
parser behind PyO3) can be measured on its own. Prints ONE JSON document
on stdout; progress goes to stderr. Driven by scripts/bench/dbbench.

    python storage_bench.py --sizes 1000,10000,100000 --repeat 5 --workdir DIR

Every operation is timed individually with perf_counter_ns and summarised
(median / p95 / min / mean, in milliseconds). Medians are what to compare;
the p95 shows jitter. Cold means the in-process record cache was cleared
first, so the whole file is parsed (and folded, in append mode).
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import shutil
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

FIELDS = ["id", "title", "qty", "status", "owner", "note"]
STATUSES = ["open", "done", "blocked"]


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def row_values(i: int) -> list[str]:
    # ~110 bytes per row, deterministic, a mix of short and longer text.
    return [
        f"r{i}",
        f"Item number {i} for the benchmark",
        str(i % 997),
        STATUSES[i % 3],
        f"owner{i % 50}",
        f"Some free text about row {i}, long enough to look like a real note field.",
    ]


def seed(data_dir: Path, collection: str, rows: int, mode: str) -> Path:
    """Write the schema and a records.tsv of `rows` rows straight to disk
    (the same way the repo's own tests seed collections). Append mode gets
    the physical `_op` first column."""
    schema = {"fields": [{"name": f} for f in FIELDS]}
    if mode == "append":
        schema["storage"] = "append"
    (data_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (data_dir / "schemas" / f"{collection}.json").write_text(json.dumps(schema))
    path = data_dir / "collections" / collection / "records.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (["_op"] if mode == "append" else []) + FIELDS
    with path.open("w", newline="") as handle:
        handle.write("\t".join(header) + "\n")
        prefix = "\t" if mode == "append" else ""
        for i in range(rows):
            handle.write(prefix + "\t".join(row_values(i)) + "\n")
    return path


def summarise(samples_ns: list[int]) -> dict:
    ms = sorted(s / 1e6 for s in samples_ns)
    n = len(ms)
    return {
        "n": n,
        "median_ms": round(statistics.median(ms), 4),
        "p95_ms": round(ms[min(n - 1, int(n * 0.95))], 4),
        "min_ms": round(ms[0], 4),
        "mean_ms": round(statistics.fmean(ms), 4),
    }


def timed(fn, count: int, before=None) -> dict:
    samples = []
    for k in range(count):
        if before:
            before()
        t0 = time.perf_counter_ns()
        fn(k)
        samples.append(time.perf_counter_ns() - t0)
    return summarise(samples)


def runtime_info() -> dict:
    info = {
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
    }
    gil = getattr(sys, "_is_gil_enabled", None)
    info["gil_enabled"] = bool(gil()) if gil else True
    jit = getattr(sys, "_jit", None)
    try:
        info["jit_enabled"] = bool(jit.is_enabled()) if jit else False
    except Exception:
        info["jit_enabled"] = None
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="1000,10000,100000")
    ap.add_argument("--modes", default="classic,append")
    ap.add_argument("--repeat", type=int, default=5, help="repeats for cold reads")
    ap.add_argument("--workdir", required=True, help="empty scratch directory")
    ap.add_argument("--seed", type=int, default=12345)
    args = ap.parse_args()

    for var in ("DBBASIC_RECORDS_CACHE_MAX_ROWS", "DBBASIC_RECORDS_CACHE_MAX_ENTRIES"):
        os.environ.pop(var, None)  # benchmark the shipped defaults

    import object_records  # noqa: E402  (needs sys.path set above)

    work = Path(args.workdir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    rng = random.Random(args.seed)

    def drop_caches() -> None:
        object_records._RECORDS_CACHE.clear()
        object_records._OIDX_CACHE.clear()

    results: dict = {"kind": "storage", "runtime": runtime_info(), "cases": {}}

    for size in [int(s) for s in args.sizes.split(",") if s]:
        for mode in [m for m in args.modes.split(",") if m]:
            name = f"{mode}_{size}"
            data_dir = work / name
            coll = "bench"
            log(f"[{name}] seeding {size} rows")
            path = seed(data_dir, coll, size, mode)
            kw = dict(base_dir=data_dir, roots=[])
            write_n = 40 if size <= 10_000 else (12 if size <= 100_000 else 4)
            read_n = 200
            case: dict = {"rows": size, "mode": mode, "file_bytes": path.stat().st_size, "ops": {}}
            ops = case["ops"]

            # Sanity: the seeded file must read back as `size` rows, or every
            # number below would be measuring the wrong thing.
            drop_caches()
            probe = object_records.list_collection_records(coll, limit=1, **kw)
            if probe["total"] != size:
                raise SystemExit(f"{name}: seeded {size} rows but read {probe['total']}")

            log(f"[{name}] cold list (parse whole file) x{args.repeat}")
            ops["cold_list_page"] = timed(
                lambda k: object_records.list_collection_records(coll, limit=50, **kw),
                args.repeat, before=drop_caches)

            log(f"[{name}] cold get x{args.repeat}")
            ids = [f"r{rng.randrange(size)}" for _ in range(max(args.repeat, read_n))]
            ops["cold_get"] = timed(
                lambda k: object_records.get_collection_record(coll, ids[k], **kw),
                args.repeat, before=drop_caches)

            drop_caches()
            object_records.list_collection_records(coll, limit=1, **kw)  # warm
            log(f"[{name}] warm reads x{read_n}")
            ops["warm_get"] = timed(
                lambda k: object_records.get_collection_record(coll, ids[k % len(ids)], **kw), read_n)
            offsets = [rng.randrange(max(1, size - 50)) for _ in range(read_n)]
            ops["warm_list_page"] = timed(
                lambda k: object_records.list_collection_records(
                    coll, limit=50, offset=offsets[k], **kw), read_n)
            ops["warm_list_filtered"] = timed(
                lambda k: object_records.list_collection_records(
                    coll, limit=50, where={"status": "open"}, **kw), min(read_n, 50))

            log(f"[{name}] writes x{write_n}")
            ops["create"] = timed(
                lambda k: object_records.create_collection_record(
                    coll, {"id": f"new{k}", "title": "created", "qty": "1",
                           "status": "open", "owner": "bench", "note": "n"}, **kw),
                write_n)
            upd_ids = [f"r{rng.randrange(size)}" for _ in range(write_n)]
            ops["update"] = timed(
                lambda k: object_records.update_collection_record(
                    coll, upd_ids[k], {"status": "done", "qty": str(k)}, **kw),
                write_n)

            if mode == "append":
                log(f"[{name}] compact")
                t0 = time.perf_counter_ns()
                object_records.compact_collection(coll, **kw)
                ops["compact"] = summarise([time.perf_counter_ns() - t0])

            results["cases"][name] = case
            shutil.rmtree(data_dir, ignore_errors=True)

    json.dump(results, sys.stdout, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
