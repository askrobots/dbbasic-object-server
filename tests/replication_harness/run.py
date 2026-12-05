"""The replication harness driver: python3 run.py [H0 S1 ...]. Runs on the
host, standard library only; started by scripts/test_replication.sh, which
builds the image and passes it in.

Environment (set by the script):
  REPL_IMAGE   the image to run
  REPL_RUN     the run id: every resource is named repl-<run>-...
  REPL_LOGS    where box logs and the summary go
  REPL_SRC     the checkout the image was built from (the fixture package)
  DOCKER       the docker command (default: docker)

Prints one OK/FAIL line per scenario and exits non-zero on any failure.
Everything it created is removed before it exits.
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cluster import Cluster, run_id  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402


def main(argv: list[str]) -> int:
    names = argv or sorted(SCENARIOS)
    unknown = [name for name in names if name not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}; known: {', '.join(sorted(SCENARIOS))}",
              file=sys.stderr)
        return 2
    image = os.environ.get("REPL_IMAGE")
    if not image:
        print("REPL_IMAGE is not set (run scripts/test_replication.sh)", file=sys.stderr)
        return 2
    run = os.environ.get("REPL_RUN") or run_id()
    logs = Path(os.environ.get("REPL_LOGS", "build/test-replication"))
    logs.mkdir(parents=True, exist_ok=True)
    src = Path(os.environ.get("REPL_SRC", Path(__file__).resolve().parents[2]))
    failed = 0
    for name in names:
        cluster = Cluster(f"{run}-{name.lower()}", image, logs, src,
                          docker=os.environ.get("DOCKER", "docker"))
        start = time.time()
        try:
            cluster.create_network()
            ok, detail = SCENARIOS[name](cluster)
        except Exception as exc:  # noqa: BLE001 - one line per scenario
            ok, detail = False, f"{type(exc).__name__}: {exc}"
            (logs / f"{name}.traceback.txt").write_text(traceback.format_exc())
        finally:
            cluster.remove_all()
        took = time.time() - start
        print(f"{'OK' if ok else 'FAIL'}: {name} in {took:.1f}s: {detail}", flush=True)
        failed += 0 if ok else 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
