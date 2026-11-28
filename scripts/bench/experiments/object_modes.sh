#!/bin/bash
# How much does an HTTP call to an object cost under each execution mode?
#   in-process (default) | DBBASIC_OBJECT_TIMEOUT_SECONDS=5 (spawn per call, the documented production setting)
#   | timeout + DBBASIC_WORKER_POOL_SIZE=N (warm pool)
# usage: object_modes.sh [PYTHON]   -- needs oha. Uses a throwaway data dir.
set -u
PY="${1:-$(cd "$(dirname "$0")/../../.." && pwd)/.venv-jit/bin/python}"
REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
run_mode() {  # label, N-requests, conns, env...
  local label="$1" n="$2" c="$3"; shift 3
  local tmp port; tmp=$(mktemp -d); port=$((20000 + RANDOM % 20000))
  mkdir -p "$tmp/objects" "$tmp/data"
  cat > "$tmp/objects/bench_hello.py" <<'PYEOF'
def GET(request):
    return {"status": "ok", "hello": "world"}
PYEOF
  (cd "$REPO" && exec env DBBASIC_OBJECTS_DIR="$tmp/objects" DBBASIC_DATA_DIR="$tmp/data" DBBASIC_ADMIN_TOKEN=t DBBASIC_MAX_CONCURRENT_EXECUTIONS=0 "$@" \
     "$PY" -m uvicorn object_server:app --host 127.0.0.1 --port "$port" --log-level warning --no-access-log >"$tmp/log" 2>&1) &
  echo $! >"$tmp/pid"
  for _ in $(seq 40); do curl -sf "http://127.0.0.1:$port/health" >/dev/null && break; sleep 0.5; done
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Token t' "http://127.0.0.1:$port/objects/bench_hello")
  if [ "$code" != 200 ]; then echo "$label: object call returned $code"; head -c 300 "$tmp/log"; kill "$(cat "$tmp/pid")"; return; fi
  oha -n "$n" -c "$c" --no-tui --output-format json -H 'Authorization: Token t' "http://127.0.0.1:$port/objects/bench_hello" |
    jq -r --arg l "$label" --arg c "$c" '"\($l)  conns=\($c)  \(.summary.requestsPerSec|floor) req/s   p50 \(.latencyPercentiles.p50*1000|.*10|floor/10) ms   p99 \(.latencyPercentiles.p99*1000|.*10|floor/10) ms   ok=\(.statusCodeDistribution["200"]//0)/\(.summary.total? // "?")"'
  kill "$(cat "$tmp/pid")" 2>/dev/null; wait 2>/dev/null; rm -rf "$tmp"
}
run_mode "in-process (default)           " 3000 1
run_mode "in-process (default)           " 3000 8
run_mode "timeout=5, spawn per call      " 40   1  DBBASIC_OBJECT_TIMEOUT_SECONDS=5
run_mode "timeout=5, spawn per call      " 80   8  DBBASIC_OBJECT_TIMEOUT_SECONDS=5
run_mode "timeout=5 + warm pool of 4     " 3000 1  DBBASIC_OBJECT_TIMEOUT_SECONDS=5 DBBASIC_WORKER_POOL_SIZE=4
run_mode "timeout=5 + warm pool of 4     " 3000 8  DBBASIC_OBJECT_TIMEOUT_SECONDS=5 DBBASIC_WORKER_POOL_SIZE=4
