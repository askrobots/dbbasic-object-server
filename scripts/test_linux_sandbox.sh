#!/usr/bin/env bash
# Run the tests that need the real sandbox: Linux, Landlock, the launcher as
# root, the tests as the server user, user code as the sandbox user.
#
#   scripts/test_linux_sandbox.sh [sandbox|full|all]      default: sandbox
#
#   sandbox  the sandbox, launcher, fork-server and worker-pool test files
#            (under a minute once the images are built)
#   full     the whole default suite, through scripts/test_fast.sh
#   all      both, one after the other
#
# macOS has no Landlock and CI runners have no root launcher, so there the
# tests that matter most for the sandbox skip. This builds the project's own
# image from one commit, adds a test layer (tests/linux_sandbox/Dockerfile:
# git, pytest, a root helper that lets a test kill a sandbox-user worker),
# and runs the tests in a throwaway container through the image's real
# entrypoint. Nothing is installed on the host; it needs docker, git and
# python3.
#
# The image and the tests both come from a clean checkout of the commit, not
# from the working tree: uncommitted changes are not tested. The test layer comes
# from this checkout, so the lane can be pointed at an older commit.
#
# Each part prints one summary line and the script exits non-zero if any part
# failed. A sandbox test that skips fails the sandbox part: there, a skip
# means the container is not the real setup.
#
# Environment:
#   LINUX_SANDBOX_COMMIT   commit to test (default: HEAD)
#   LINUX_SANDBOX_SHARDS   shards for `full` (default: 4)
#   LINUX_SANDBOX_LOGS     where the logs go (default: build/test-linux-sandbox)
#   LINUX_SANDBOX_ALLOW_SKIPS=1  let a sandbox test skip (a kernel without a
#                          Landlock feature); the skips are still listed
#   LINUX_SANDBOX_KEEP=1   keep the two images afterwards (faster next run)
#   LINUX_SANDBOX_TMPFS=1  the container's /tmp is a RAM disk (a host whose disk
#                          is slow at fsync; the gate's remote runners set it)
#   DOCKER                 the docker command (default: docker)
set -u
cd "$(dirname "$0")/.."
REPO="$PWD"
DOCKER="${DOCKER:-docker}"
PART="${1:-sandbox}"
case "$PART" in sandbox|full|all) ;; *) echo "usage: $0 [sandbox|full|all]" >&2; exit 2;; esac
SHARDS="${LINUX_SANDBOX_SHARDS:-4}"
case "$SHARDS" in ''|*[!0-9]*|0) echo "LINUX_SANDBOX_SHARDS must be a positive integer" >&2; exit 2;; esac

# The files of the `sandbox` part. A file the commit does not have is an error.
SANDBOX_FILES="
tests/test_object_sandbox.py
tests/test_object_sandbox_launcher.py
tests/test_object_sandbox_fork_server.py
tests/test_object_sandbox_worker_log.py
tests/test_object_schedule_sandbox.py
tests/test_object_worker_pool.py
tests/test_object_server_worker_pool.py
tests/test_worker_pool_real_pages.py
tests/test_linux_sandbox_signal_helper.py
"

COMMIT="$(git rev-parse --verify --quiet "${LINUX_SANDBOX_COMMIT:-HEAD}^{commit}")" || {
  echo "not a commit: ${LINUX_SANDBOX_COMMIT:-HEAD}" >&2; exit 2; }
SHORT="$(git rev-parse --short=12 "$COMMIT")"
GIT_COMMON="$(git rev-parse --path-format=absolute --git-common-dir)"
LOGS="${LINUX_SANDBOX_LOGS:-build/test-linux-sandbox}"
rm -rf "$LOGS"; mkdir -p "$LOGS"; LOGS="$(cd "$LOGS" && pwd)"
# The tests run as the image's server user, not as whoever runs this: on a
# Linux host (unlike Docker Desktop's file sharing) the bind-mounted log
# directory keeps its owner and mode, so it must be writable by anyone.
chmod 777 "$LOGS"
BASE_IMAGE="dbbasic-linux-sandbox:base-$SHORT"
TEST_IMAGE="dbbasic-linux-sandbox:test-$SHORT"
NAME="dbbasic-linux-sandbox-$SHORT-$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/test-linux-sandbox.XXXXXX")"

cleanup() {
  "$DOCKER" rm -f "$NAME" >/dev/null 2>&1
  if [ "${LINUX_SANDBOX_KEEP:-0}" != 1 ]; then
    "$DOCKER" rmi "$TEST_IMAGE" "$BASE_IMAGE" >/dev/null 2>&1
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# A checkout of exactly that commit, with its own small git directory that
# borrows this repository's objects (nothing is copied, nothing here is
# written). The tests get a real checkout whose HEAD is the commit: a few of
# them read an earlier release out of git history.
git clone -q --shared --no-checkout "$REPO" "$WORK/src" \
  && git -C "$WORK/src" -c advice.detachedHead=false checkout -q --detach "$COMMIT" \
  || { echo "could not check out $SHORT" >&2; exit 1; }

echo "building the image of $SHORT and the test layer (log: $LOGS/build.log)"
{
  "$DOCKER" build -t "$BASE_IMAGE" --build-arg BUILD_COMMIT="$COMMIT" "$WORK/src" \
    && "$DOCKER" build -t "$TEST_IMAGE" --build-arg BASE="$BASE_IMAGE" "$REPO/tests/linux_sandbox"
} > "$LOGS/build.log" 2>&1 || { echo "FAIL: the image build failed; see $LOGS/build.log" >&2; tail -20 "$LOGS/build.log" >&2; exit 1; }

# In the container the checkout is mounted read-only at /src and the borrowed
# objects, read-only, at /gitobjects.
printf '/gitobjects\n' > "$WORK/src/.git/objects/info/alternates"

in_container() {   # in_container <log> <command...>: the image's real entrypoint runs the command
  local log="$1"; shift
  local tmpfs=()
  [ "${LINUX_SANDBOX_TMPFS:-0}" = 1 ] && tmpfs=(--tmpfs /tmp:rw,exec,nosuid)
  "$DOCKER" run --rm --name "$NAME" -e TZ=UTC ${tmpfs[@]+"${tmpfs[@]}"} \
    -v "$WORK/src":/src:ro -v "$GIT_COMMON/objects":/gitobjects:ro -v "$LOGS":/logs \
    -w /src "$TEST_IMAGE" "$@" > "$log" 2>&1
}

FAILED=0

run_sandbox() {
  local start rc
  start=$(date +%s)
  # shellcheck disable=SC2086
  in_container "$LOGS/sandbox.log" python -m pytest -p no:cacheprovider -rs -v $SANDBOX_FILES
  rc=$?
  python3 - "$LOGS/sandbox.log" "$rc" "$start" "$SHORT" "${LINUX_SANDBOX_ALLOW_SKIPS:-0}" <<'PYEOF'
import re, sys, time
log, rc, start, short = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
text = open(log, errors="replace").read().splitlines()
last = next((l for l in reversed(text) if re.search(r" in [\d.]+s", l)), "")
tot = dict(passed=0, failed=0, skipped=0, error=0)
for num, word in re.findall(r"(\d+) (passed|failed|skipped|errors?)", last):
    tot["error" if word.startswith("error") else word] += int(num)
real = any("workers run as dbbasic-sandbox" in l for l in text)
bad = []
if rc != 0 or not last:
    bad.append(f"pytest exit {rc}")
if not real:
    bad.append("the root launcher did not start")
if tot["skipped"] and sys.argv[5] != "1":
    bad.append("a sandbox test skipped: this is not the real setup")
if not tot["passed"]:
    bad.append("nothing ran")
status = "FAIL" if bad or tot["failed"] or tot["error"] else "OK"
print(f"{status}: sandbox files at {short}: {tot['passed']} passed, {tot['failed']} failed, "
      f"{tot['skipped']} skipped, {tot['error']} errors in {int(time.time()) - start}s (log: {log})")
for b in bad:
    print("  " + b, file=sys.stderr)
for l in text:
    if l.startswith(("SKIPPED", "FAILED", "ERROR")):
        print("  " + l, file=sys.stderr)
sys.exit(0 if status == "OK" else 1)
PYEOF
}

run_full() {
  local rc line
  in_container "$LOGS/full.log" sh -c \
    "TEST_FAST_LOGS=/logs/test-fast PYTHON=python bash scripts/test_fast.sh $SHARDS"
  rc=$?
  # The shard logs belong to the container's user: on a Linux host whoever
  # runs this could not remove them afterwards. Hand them over (as root, in
  # the same image, bypassing its launcher entrypoint).
  "$DOCKER" run --rm --user 0 --entrypoint chmod -v "$LOGS":/logs "$TEST_IMAGE" -R a+rwX /logs >/dev/null 2>&1
  line="$(grep -E '^(OK|FAIL): [0-9]+ passed' "$LOGS/full.log" | tail -1)"
  if [ -z "$line" ]; then
    echo "FAIL: whole suite at $SHORT: no summary line (exit $rc); see $LOGS/full.log"
    return 1
  fi
  # test_fast.sh names its logs by their path inside the container.
  echo "${line%% (logs:*}; whole suite at $SHORT (logs: $LOGS/full.log, $LOGS/test-fast/shard-*.log)"
  if [ "$rc" -ne 0 ]; then
    grep -h -E '^(FAILED|ERROR) ' "$LOGS"/test-fast/shard-*.log 2>/dev/null | sort -u | sed 's/^/  /' >&2
    return 1
  fi
  case "$line" in OK:*) return 0;; *) return 1;; esac
}

case "$PART" in sandbox|all) run_sandbox || FAILED=1;; esac
case "$PART" in full|all) run_full || FAILED=1;; esac
exit "$FAILED"
