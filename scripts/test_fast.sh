#!/usr/bin/env bash
# Run the whole default test suite across several pytest processes at once.
#
#   scripts/test_fast.sh [SHARDS]        default: one per logical CPU, at most 12
#
# The test files are split into SHARDS groups of about equal measured time
# (scripts/test_fast_weights.tsv), each group runs in its own pytest process
# with its own --basetemp, and the result is one summary line. The plain
# command (`pytest`) is unchanged and remains the reference.
#
# It fails if any shard fails, or if the shards together ran a different number
# of tests than a plain `pytest --collect-only` selects (a shard can never
# silently drop a test). The deselected count is the plain collect's: those
# tests are never handed to a shard, so a shard cannot report them.
#
# Environment:
#   PYTHON            interpreter to use (default: python3)
#   TEST_FAST_LOGS    where each shard's log goes (default: build/test-fast)
#   TEST_FAST_KEEP=1  keep the per-shard basetemp directories on success
set -u
cd "$(dirname "$0")/.."
export TZ=UTC
PY="${PYTHON:-python3}"
LOGS="${TEST_FAST_LOGS:-build/test-fast}"

default_shards() {
  local n
  n=$(sysctl -n hw.ncpu 2>/dev/null || nproc 2>/dev/null || echo 4)
  [ "$n" -gt 12 ] && n=12
  echo "$n"
}
SHARDS="${1:-$(default_shards)}"
case "$SHARDS" in ''|*[!0-9]*|0) echo "usage: $0 [SHARDS]  (SHARDS is a positive integer)" >&2; exit 2;; esac

rm -rf "$LOGS"; mkdir -p "$LOGS"
# Per-shard --basetemp lives OUTSIDE the repository: the record layer refuses
# a check-object override root that sits inside the repo, so a basetemp under
# build/ makes every test that stages locked checks fail.
BASE="$(mktemp -d "${TMPDIR:-/tmp}/test-fast.XXXXXX")"
START=$(date +%s)

# Collect exactly what plain `pytest` would run (same addopts, same -m filter).
"$PY" -m pytest --collect-only -qq -p no:cacheprovider > "$LOGS/collect.txt" 2>&1
CRC=$?
if [ "$CRC" -ne 0 ]; then
  echo "collection failed (exit $CRC); see $LOGS/collect.txt" >&2; tail -20 "$LOGS/collect.txt" >&2; exit 1
fi

"$PY" - "$SHARDS" "$LOGS" scripts/test_fast_weights.tsv <<'PYEOF' || exit 1
import collections, re, sys
shards, logs, weights_path = int(sys.argv[1]), sys.argv[2], sys.argv[3]
counts = collections.Counter()
collected = None
for line in open(f"{logs}/collect.txt"):
    if "::" in line and line.startswith("tests/"):
        counts[line.split("::", 1)[0]] += 1
    m = re.match(r"(\d+)(?:/\d+)? tests? collected(?: \((\d+) deselected\))?", line)
    if m:
        collected = (int(m.group(1)), int(m.group(2) or 0))
if collected is None or sum(counts.values()) != collected[0]:
    sys.exit(f"could not account for the collected tests: ids={sum(counts.values())} summary={collected}")
weights = {}
for line in open(weights_path):
    if line.strip() and not line.startswith("#"):
        name, secs = line.split("\t"); weights[name] = float(secs)
cost = {f: weights.get(f, n * 0.06) for f, n in counts.items()}
buckets = [[0.0, []] for _ in range(shards)]
for f in sorted(counts, key=lambda f: -cost[f]):          # longest first, onto the lightest shard
    b = min(buckets, key=lambda b: b[0]); b[0] += cost[f]; b[1].append(f)
planned = 0
for i, (_, files) in enumerate(buckets, 1):
    if files:
        open(f"{logs}/shard-{i}.files", "w").write("\n".join(sorted(files)) + "\n")
        planned += sum(counts[f] for f in files)
assert planned == collected[0]
open(f"{logs}/expected", "w").write(f"{collected[0]} {collected[1]}\n")
PYEOF

pids=()
for list in "$LOGS"/shard-*.files; do
  n=${list##*shard-}; n=${n%.files}
  # shellcheck disable=SC2046
  ( "$PY" -m pytest -q -p no:cacheprovider -o tmp_path_retention_policy=failed --basetemp="$BASE/$n" $(cat "$list") > "$LOGS/shard-$n.log" 2>&1
    echo $? > "$LOGS/shard-$n.rc" ) &
  pids+=($!)
done
wait "${pids[@]}"

"$PY" - "$LOGS" "$START" <<'PYEOF'
import glob, re, sys, time
logs, start = sys.argv[1], int(sys.argv[2])
tot = dict(passed=0, failed=0, skipped=0, deselected=0, error=0, xfailed=0, xpassed=0)
bad = []
for rc_path in sorted(glob.glob(f"{logs}/shard-*.rc")):
    n = re.search(r"shard-(\d+)\.rc", rc_path).group(1)
    rc = int(open(rc_path).read().strip() or 1)
    text = open(f"{logs}/shard-{n}.log", errors="replace").read().splitlines()
    last = next((l for l in reversed(text) if re.search(r" in [\d.]+s", l)), "")
    for num, word in re.findall(r"(\d+) (passed|failed|skipped|deselected|errors?|xfailed|xpassed)", last):
        tot["error" if word.startswith("error") else word] += int(num)
    if rc != 0 or not last:
        bad.append(f"shard {n} exit {rc} ({logs}/shard-{n}.log)")
exp_run, exp_desel = map(int, open(f"{logs}/expected").read().split())
ran = tot["passed"] + tot["failed"] + tot["skipped"] + tot["error"] + tot["xfailed"] + tot["xpassed"]
if ran != exp_run:
    bad.append(f"ran {ran} tests, a plain collect selects {exp_run}")
status = "FAIL" if bad or tot["failed"] or tot["error"] else "OK"
print(f"{status}: {tot['passed']} passed, {tot['failed']} failed, {tot['skipped']} skipped, "
      f"{exp_desel} deselected (by the default -m filter), {tot['error']} errors in {int(time.time()) - start}s "
      f"across {len(glob.glob(f'{logs}/shard-*.rc'))} shards (logs: {logs}/shard-*.log)")
for b in bad:
    print("  " + b, file=sys.stderr)
sys.exit(0 if status == "OK" else 1)
PYEOF
RC=$?
if [ "$RC" -eq 0 ] && [ "${TEST_FAST_KEEP:-0}" != 1 ]; then rm -rf "$BASE"; else echo "basetemp kept: $BASE"; fi
exit "$RC"
