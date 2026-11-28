#!/usr/bin/env python3
"""End-to-end: what does swapping the torn-tail scan do to a real append-mode
create? Monkeypatches object_records._repair_torn_tail IN THIS PROCESS ONLY
(the repo's source is not edited) with a copy of its logic that scans bytes
with a pluggable function, then times create_collection_record with the
records cache warm -- the situation of any collection that has been listed.

  python experiments/end_to_end_create.py --rows 20000,100000 --creates 12
"""
from __future__ import annotations

import argparse
import hashlib
import statistics
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import object_records as R  # noqa: E402
import storage_bench  # noqa: E402
from committed_prefix import parity_bytes, rust_bytes  # noqa: E402

ORIGINAL = R._repair_torn_tail


def make_repair(scan):
    """Same decisions as the original (skip on a matching warm sidecar, anchor
    on a partial one), but the scan is scan(bytes) -> byte offset."""
    def repair(path: Path) -> None:
        signature = R._stat_signature(path)
        if signature is None:
            return
        size = signature[1]
        if size == 0:
            return
        cache_key = str(path.resolve(strict=False))
        anchor = 0
        oidx = R._OIDX_CACHE.get(cache_key)
        if oidx is not None:
            ino, covered, _ = oidx
            if ino == signature[2] and 0 < covered <= size:
                if covered == size:
                    return
                anchor = covered
        with path.open("rb+") as handle:
            handle.seek(anchor)
            data = handle.read(size - anchor)
            committed = anchor + scan(data)
            if committed < size:
                handle.truncate(committed)
    return repair


VARIANTS = {"original": ORIGINAL, "parity (python)": make_repair(parity_bytes)}
if rust_bytes:
    VARIANTS["rust (pyo3)"] = make_repair(rust_bytes)


def run(variant: str, rows: int, creates: int) -> tuple[float, float, str]:
    R._repair_torn_tail = VARIANTS[variant]
    d = Path(tempfile.mkdtemp())
    storage_bench.seed(d, "bench", rows, "append")
    kw = dict(base_dir=d, roots=[])
    R._RECORDS_CACHE.clear(); R._OIDX_CACHE.clear()
    R.list_collection_records("bench", limit=50, **kw)           # warm the cache like a page view
    R.create_collection_record("bench", {"id": "warmup", "title": "x"}, **kw)
    samples = []
    for k in range(creates):
        t = time.perf_counter()
        R.create_collection_record(
            "bench", {"id": f"n{k}", "title": "created", "qty": "1", "status": "open", "owner": "o", "note": "n"}, **kw)
        samples.append((time.perf_counter() - t) * 1000)
    digest = hashlib.sha256((d / "collections/bench/records.tsv").read_bytes()).hexdigest()[:12]
    samples.sort()
    return statistics.median(samples), samples[int(len(samples) * 0.95) - 1], digest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default="20000,100000")
    ap.add_argument("--creates", type=int, default=12)
    args = ap.parse_args()
    print(f"{'rows':>8}  {'variant':<18} {'median ms':>10} {'p95 ms':>9}  {'speedup':>8}  file sha256[:12]")
    for rows in [int(x) for x in args.rows.split(",")]:
        base = None
        digests = set()
        for name in VARIANTS:
            med, p95, dig = run(name, rows, args.creates)
            base = base or med
            digests.add(dig)
            print(f"{rows:>8}  {name:<18} {med:>10.2f} {p95:>9.2f}  {base / med:>7.1f}x  {dig}")
        print(f"{'':>8}  identical file bytes across variants: {'YES' if len(digests) == 1 else 'NO (!)'}")
    R._repair_torn_tail = ORIGINAL
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
