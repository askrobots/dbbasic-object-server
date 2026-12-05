#!/usr/bin/env bash
# The replication harness: real boxes in Docker, faults applied from outside.
#
#   scripts/test_replication.sh [H0 S1 ...]      default: every scenario
#
# Builds the project's own image from a clean checkout of one commit (as
# scripts/test_linux_sandbox.sh does), then runs tests/replication_harness/
# run.py on the host. Each box is a server container (two uvicorn workers) and
# a daemon container on one pair of named volumes. Boxes sit on a network made
# with `docker network create --internal`: nothing reaches the internet and
# no port is published; the driver talks to a box only through `docker exec`.
#
# Everything created is named repl-<run>-... (and labelled repl.run=<run>) and
# removed on exit, the image too unless REPL_HARNESS_KEEP=1. One OK/FAIL line
# per scenario; the exit status is non-zero when any failed. Needs docker, git
# and python3 on the host; installs nothing.
#
# The BUILD can reach the internet: when they are not in Docker's cache, it
# pulls the base image (python:3.14-slim) and pip-installs the server's
# packages from PyPI, as scripts/test_linux_sandbox.sh does. The boxes never
# can (the network is --internal). REPL_HARNESS_OFFLINE=1 makes the build
# fetch nothing: it refuses to start unless every base image is already
# present, and builds with --network=none, so a RUN step that is not cached
# fails instead of going to PyPI.
#
# Environment:
#   REPL_HARNESS_COMMIT    commit to test (default: HEAD)
#   REPL_HARNESS_WORKTREE=1  build the working tree instead (local iteration;
#                          uncommitted changes ARE tested then)
#   REPL_HARNESS_LOGS      where the logs go (default: build/test-replication)
#   REPL_HARNESS_KEEP=1    keep the image afterwards (to look at it; the layer cache
#                          makes the next build fast either way)
#   REPL_HARNESS_BUDGET    seconds the whole run may take (default: 360)
#   REPL_HARNESS_OFFLINE=1 build only from what Docker already has (see above)
#   DOCKER                 the docker command (default: docker)
set -u
cd "$(dirname "$0")/.."
REPO="$PWD"
DOCKER="${DOCKER:-docker}"
BUDGET="${REPL_HARNESS_BUDGET:-360}"
case "$BUDGET" in ''|*[!0-9]*) echo "REPL_HARNESS_BUDGET must be seconds" >&2; exit 2;; esac

COMMIT="$(git rev-parse --verify --quiet "${REPL_HARNESS_COMMIT:-HEAD}^{commit}")" || {
  echo "not a commit: ${REPL_HARNESS_COMMIT:-HEAD}" >&2; exit 2; }
SHORT="$(git rev-parse --short=12 "$COMMIT")"
RUN="$(date +%s | tail -c 7 | tr -cd '0-9')$$"
LOGS="${REPL_HARNESS_LOGS:-build/test-replication}"
rm -rf "$LOGS"; mkdir -p "$LOGS"; LOGS="$(cd "$LOGS" && pwd)"
IMAGE="repl-$RUN-image:$SHORT"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/test-replication.XXXXXX")"

cleanup() {
  local ids
  ids="$("$DOCKER" ps -aq --filter "name=repl-$RUN-" 2>/dev/null)"
  [ -n "$ids" ] && "$DOCKER" rm -f $ids >/dev/null 2>&1
  ids="$("$DOCKER" volume ls -q --filter "name=repl-$RUN-" 2>/dev/null)"
  [ -n "$ids" ] && "$DOCKER" volume rm -f $ids >/dev/null 2>&1
  ids="$("$DOCKER" network ls -q --filter "name=repl-$RUN-" 2>/dev/null)"
  [ -n "$ids" ] && "$DOCKER" network rm $ids >/dev/null 2>&1
  if [ "${REPL_HARNESS_KEEP:-0}" != 1 ]; then
    "$DOCKER" rmi "$IMAGE" >/dev/null 2>&1
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if [ "${REPL_HARNESS_WORKTREE:-0}" = 1 ]; then
  SRC="$REPO"
  echo "building the WORKING TREE (uncommitted changes included) as $IMAGE (log: $LOGS/build.log)"
else
  # A checkout of exactly that commit that borrows this repository's objects.
  git clone -q --shared --no-checkout "$REPO" "$WORK/src" \
    && git -C "$WORK/src" -c advice.detachedHead=false checkout -q --detach "$COMMIT" \
    || { echo "could not check out $SHORT" >&2; exit 1; }
  SRC="$WORK/src"
  echo "building the image of $SHORT as $IMAGE (log: $LOGS/build.log)"
fi

BUILD_FLAGS=()
if [ "${REPL_HARNESS_OFFLINE:-0}" = 1 ]; then
  # Every external FROM image must already be here; then nothing is pulled.
  for base in $(awk 'toupper($1) == "FROM" { print $2 }' "$SRC/Dockerfile" | sort -u); do
    grep -qiE "^FROM[[:space:]].*[[:space:]]AS[[:space:]]+$base([[:space:]]|\$)" "$SRC/Dockerfile" && continue
    "$DOCKER" image inspect "$base" >/dev/null 2>&1 || {
      echo "REPL_HARNESS_OFFLINE=1: base image $base is not in Docker's cache; refusing to build" \
           "(it would be pulled). Build once online, or unset REPL_HARNESS_OFFLINE." >&2
      exit 2; }
  done
  BUILD_FLAGS=(--network=none)
  echo "offline: building from cached images and layers only"
fi

start=$(date +%s)
"$DOCKER" build ${BUILD_FLAGS[@]+"${BUILD_FLAGS[@]}"} -t "$IMAGE" --build-arg BUILD_COMMIT="$COMMIT" "$SRC" > "$LOGS/build.log" 2>&1 \
  || { echo "FAIL: the image build failed; see $LOGS/build.log" >&2; tail -20 "$LOGS/build.log" >&2; exit 1; }
echo "image built in $(( $(date +%s) - start ))s"

# The driver and its scenarios come from the same checkout as the image.
REPL_IMAGE="$IMAGE" REPL_RUN="$RUN" REPL_LOGS="$LOGS" REPL_SRC="$SRC" DOCKER="$DOCKER" \
  python3 "$SRC/tests/replication_harness/run.py" "$@" &
driver=$!
# The budget: a run over it is a failure (polled, so nothing is left behind).
over=0
while kill -0 "$driver" 2>/dev/null; do
  if [ $(( $(date +%s) - start )) -ge "$BUDGET" ]; then
    kill "$driver" 2>/dev/null
    over=1
    echo "FAIL: over the ${BUDGET}s budget" >&2
    break
  fi
  sleep 1
done
wait "$driver"
rc=$?
[ "$over" = 1 ] && rc=1
total=$(( $(date +%s) - start ))
echo "replication harness: exit $rc in ${total}s (logs: $LOGS)"
exit "$rc"
