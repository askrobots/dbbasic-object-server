#!/bin/bash
# A REAL page (app-notes /notes, rendered by site_view_render) under each object-execution mode.
# One page view = one object execution (the HTML shell) + the browser's follow-up API calls
# (list + schema), which are NOT object executions. Measures all three, per mode.
# usage: real_page_modes.sh [PYTHON]   -- needs oha, jq, curl. Everything lives in a temp dir.
set -u
REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
PY="${1:-$REPO/.venv-jit/bin/python}"
run_mode() {  # label, shell-requests, conns, env...
  local label="$1" n="$2" c="$3"; shift 3
  local tmp port base; tmp=$(mktemp -d); port=$((20000 + RANDOM % 20000)); base="http://127.0.0.1:$port"
  mkdir -p "$tmp/objects" "$tmp/data"
  (cd "$REPO" && DBBASIC_DATA_DIR="$tmp/data" "$PY" - "$tmp" <<'PYEOF'
import sys
from pathlib import Path
import object_packages
tmp = Path(sys.argv[1])
for name in ("app-projects", "app-views", "app-notes"):
    object_packages.install_package(name, root=Path("packages"), base_dir=tmp / "data", object_roots=[tmp / "objects"])
PYEOF
  ) || { echo "install failed"; return; }
  (cd "$REPO" && exec env DBBASIC_OBJECTS_DIR="$tmp/objects" DBBASIC_DATA_DIR="$tmp/data" DBBASIC_ADMIN_TOKEN=t DBBASIC_ENABLE_SITE_ROUTES=true \
     DBBASIC_MAX_CONCURRENT_EXECUTIONS=0 DBBASIC_MAX_CONCURRENT_REQUESTS=0 "$@" \
     "$PY" -m uvicorn object_server:app --host 127.0.0.1 --port "$port" --log-level warning --no-access-log >"$tmp/log" 2>&1) &
  echo $! >"$tmp/pid"
  for _ in $(seq 40); do curl -sf "$base/health" >/dev/null && break; sleep 0.5; done
  for i in $(seq 200); do curl -s -o /dev/null -X POST -H 'Authorization: Token t' -H 'Content-Type: application/json' \
      -d "{\"content\":\"note $i about something moderately long to look real\"}" "$base/collections/notes/records"; done
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Token t' "$base/notes")
  [ "$code" = 200 ] || { echo "$label: /notes returned $code"; head -c 300 "$tmp/log"; kill "$(cat "$tmp/pid")"; return; }
  one() {  # name, n, conns, path
    oha -n "$2" -c "$3" --no-tui --output-format json -H 'Authorization: Token t' "$base$4" |
      jq -r --arg l "$label" --arg w "$1" --arg c "$3" \
        '"\($l) \($w|.+"              "|.[0:14]) c=\($c)  \(.summary.requestsPerSec|floor) req/s  p50 \(.latencyPercentiles.p50*1000|.*10|floor/10) ms  p99 \(.latencyPercentiles.p99*1000|.*10|floor/10) ms  ok \(.statusCodeDistribution["200"]//0)"'
  }
  one "page shell"  "$n" "$c" /notes
  one "list API"    1000 "$c" "/collections/notes?limit=50"
  one "schema API"  1000 "$c" /api/schema/notes
  kill "$(cat "$tmp/pid")" 2>/dev/null; wait 2>/dev/null; rm -rf "$tmp"
}
for c in 1 8; do
  run_mode "in-process        " 1500 $c
  run_mode "timeout=5 spawn   " $((c == 1 ? 40 : 80)) $c DBBASIC_OBJECT_TIMEOUT_SECONDS=5
  run_mode "timeout=5 + pool 4" 1500 $c DBBASIC_OBJECT_TIMEOUT_SECONDS=5 DBBASIC_WORKER_POOL_SIZE=4
done
