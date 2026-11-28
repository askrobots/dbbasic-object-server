#!/usr/bin/env python3
"""Seed a throwaway data dir and request-URL lists for the HTTP benchmark.

    python seed_tsv.py DATA_DIR URL_DIR BASE_URL ROWS

Creates, directly on disk (plain TSV + schema JSON, like the repo's tests):
  bench          classic,  ROWS rows   -- read and update targets
  bench_log      append,   ROWS rows   -- create target (append mode)
  bench_small    classic,  1000 rows   -- create target (classic mode)

and writes URL files (one URL per line) that oha cycles through, so the
requests hit random ids/offsets instead of one hot row. A fixed seed means
every server variant sees the identical request sequence.
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from storage_bench import seed  # noqa: E402


def main() -> int:
    data_dir, url_dir, base, rows = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3].rstrip("/"), int(sys.argv[4])
    url_dir.mkdir(parents=True, exist_ok=True)
    seed(data_dir, "bench", rows, "classic")
    seed(data_dir, "bench_log", rows, "append")
    seed(data_dir, "bench_small", 1000, "classic")

    rng = random.Random(777)
    n = 2000
    (url_dir / "get_one.txt").write_text(
        "\n".join(f"{base}/collections/bench/records/r{rng.randrange(rows)}" for _ in range(n)) + "\n")
    (url_dir / "list_page.txt").write_text(
        "\n".join(f"{base}/collections/bench/records?limit=50&offset={rng.randrange(max(1, rows - 50))}"
                  for _ in range(n)) + "\n")
    (url_dir / "update_one.txt").write_text(
        "\n".join(f"{base}/collections/bench/records/r{rng.randrange(rows)}" for _ in range(n)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
