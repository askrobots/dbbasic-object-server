#!/usr/bin/env python3
"""Experiment: faster replacements for object_records._committed_prefix_len.

_committed_prefix_len is a pure-Python, one-character-at-a-time loop, and
_repair_torn_tail runs it over the WHOLE records.tsv on every append-mode
write whenever the id->offset sidecar cache is not warm (which, for any
collection under DBBASIC_RECORDS_CACHE_MAX_ROWS, is the usual case).

Candidates, all returning the same thing (the length of the prefix that ends
at the last "\\n" outside a quoted field):

  original   the repo's loop, over str
  parity     pure Python on bytes: the loop's quote state is just "is the
             number of '"' seen so far odd?" ('""' inside a quote is two
             toggles = no change), so rfind('\\n') + bytes.count('"') run at C
             speed with no Rust at all
  rust       dbbasic_storage.committed_prefix_len (PyO3), if built
  c          c/dbbasic_storage_c (plain C extension), if built: the same
             forward state machine as rust, and the parity idea in C

  python experiments/committed_prefix.py [--rows 100000] [--fuzz 300000]

Nothing here is imported by the server; it only measures and cross-checks.
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import object_records  # noqa: E402

current = object_records._committed_prefix_len      # what the server runs now (the parity fix, on str)


def _load_original():
    """The per-character loop this all started from, straight from git HEAD (the working tree has the fix)."""
    import importlib.util
    import subprocess
    import tempfile
    src = subprocess.run(["git", "show", "HEAD:object_records.py"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    f = Path(tempfile.mkdtemp()) / "object_records_head.py"
    f.write_text(src)
    spec = importlib.util.spec_from_file_location("object_records_head", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._committed_prefix_len


original = _load_original()


def parity_bytes(data: bytes) -> int:
    """Byte offset just past the last newline that sits outside a quoted
    field. O(n) total: quotes are counted once per segment, never twice."""
    tail_quotes = 0           # quotes in data[end:]
    total = data.count(b'"')
    end = len(data)
    while True:
        i = data.rfind(b"\n", 0, end)
        if i < 0:
            return 0
        tail_quotes += data.count(b'"', i + 1, end)
        if (total - tail_quotes) % 2 == 0:   # even quotes before i: not inside a field
            return i + 1
        end = i


try:
    import dbbasic_storage  # built by: maturin develop (see rust/dbbasic_storage)
    rust_bytes = dbbasic_storage.committed_prefix_len
except ImportError:
    rust_bytes = None


try:
    sys.path.insert(0, str(REPO / "c" / "dbbasic_storage_c" / "build"))
    import dbbasic_storage_c  # built by: c/dbbasic_storage_c/build.sh
    c_parity, c_forward = dbbasic_storage_c.committed_prefix_len, dbbasic_storage_c.committed_prefix_len_forward
except ImportError:
    c_parity = c_forward = None


def char_to_byte(text: str, k: int) -> int:
    return len(text[:k].encode("utf-8", errors="surrogateescape"))


def fuzz(n: int) -> int:
    rng = random.Random(2026)
    alphabet = ['a', 'b', '\t', '\n', '\n', '"', '"', 'é', '🚀', '\r', ' ']
    bad = 0
    for _ in range(n):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 40)))
        want = char_to_byte(text, original(text))
        data = text.encode("utf-8")
        got = {"parity": parity_bytes(data), "current": char_to_byte(text, current(text))}
        if rust_bytes:
            got["rust"] = rust_bytes(data)
        if c_parity:
            got["c parity"] = c_parity(data)
            got["c forward"] = c_forward(data)
        for name, v in got.items():
            if v != want:
                bad += 1
                if bad <= 5:
                    print(f"MISMATCH {name}: text={text!r} want={want} got={v}")
    return bad


def best_of(fn, arg, repeat=5) -> float:
    best = 1e9
    for _ in range(repeat):
        t = time.perf_counter()
        fn(arg)
        best = min(best, time.perf_counter() - t)
    return best * 1000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=100000)
    ap.add_argument("--fuzz", type=int, default=300000)
    args = ap.parse_args()

    print(f"fuzz: {args.fuzz} random strings (quotes, newlines, multi-byte, emoji, CR) ...", flush=True)
    bad = fuzz(args.fuzz)
    print("fuzz result:", "ALL IDENTICAL to the original" if bad == 0 else f"{bad} MISMATCHES")
    if bad:
        return 1

    # A realistic file: the same rows the benchmark seeds, plus quoted multi-line cells.
    import storage_bench
    import tempfile
    d = Path(tempfile.mkdtemp())
    p = storage_bench.seed(d, "bench", args.rows, "append")
    with p.open("a", newline="") as f:
        f.write('\tq1\t"has a ""quote"" and\na newline"\t1\topen\to\tn\n')
    data = p.read_bytes()
    text = data.decode("utf-8", errors="surrogateescape")
    want = char_to_byte(text, original(text))
    print(f"\nfile: {len(data)/1e6:.1f} MB, {args.rows} rows (+1 multi-line quoted row)")
    rows = [("original (git HEAD: python loop, str)", best_of(original, text, 3), char_to_byte(text, original(text))),
            ("python fix in the server (parity, str)", best_of(current, text, 20), char_to_byte(text, current(text))),
            ("python parity on bytes", best_of(parity_bytes, data, 20), parity_bytes(data))]
    if rust_bytes:
        rows.append(("rust (pyo3, memchr2 forward)", best_of(rust_bytes, data, 20), rust_bytes(data)))
    if c_parity:
        rows.append(("c (forward state machine)", best_of(c_forward, data, 20), c_forward(data)))
        rows.append(("c (parity, walk back)", best_of(c_parity, data, 20), c_parity(data)))
    base = rows[0][1]
    for name, ms, got in rows:
        print(f"  {name:<40} {ms:9.3f} ms   {base / ms:8.1f}x   {'ok' if got == want else 'WRONG ANSWER'}")
    print("\n(the original also pays a decode before and an encode after, which the byte versions skip)")
    t = time.perf_counter(); text2 = data.decode("utf-8", errors="surrogateescape"); char_to_byte(text2, original(text2)); full = (time.perf_counter() - t) * 1000
    print(f"  whole original path incl. decode/encode: {full:.1f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
