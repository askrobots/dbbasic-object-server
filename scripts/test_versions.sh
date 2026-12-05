#!/usr/bin/env bash
# Run the default test suite on other Python versions, in containers, sharded.
#
#   scripts/test_versions.sh [-c COMMIT] [-j SHARDS] [VERSION...]
#
#   VERSION   a Python version from the CI matrix: 3.12, 3.14 or 3.14t
#             (free-threaded); any 3.N works. Default: 3.12 3.14
#   -c        the commit to test (default: HEAD). Only committed work is
#             tested: the script makes its own clean clone of that commit, so
#             nothing uncommitted in the working tree can leak in.
#   -j        pytest processes per version (default: Docker's CPU count minus
#             two, at least 1, at most 12)
#
# For each version, one container does what .github/workflows/tests.yml does
# (new venv, `pip install -e ".[test]"`, then the `exchange` extra if it
# installs) and then runs that commit's scripts/test_fast.sh, which splits the
# suite into SHARDS pytest processes and checks that together they ran exactly
# the tests a plain `pytest` selects. Versions run one after another, so each
# has the CPUs to itself.
#
# Prints one line per version, test_fast.sh's own summary line with the
# version and wall time added ("OK: N passed, ..." or "FAIL: ..."), and exits
# non-zero if any version failed.
#
# Needs docker and git, and the network (base image the first time, pip every
# time). Images are named ci-py:VERSION and are built from scripts/ci-image
# when missing.
#
# Environment:
#   TEST_VERSIONS_LOGS    where logs go (default: build/test-versions);
#                         per version: run.log and shards/shard-*.log
#   TEST_VERSIONS_IMAGE   image name without the tag (default: ci-py)
#   TEST_VERSIONS_TMPFS=1 the container's /tmp (where the tests' temp files go)
#                         is a RAM disk: on a host whose disk is slow at fsync
#                         the suite's temp files otherwise set its pace. The
#                         gate's remote runners set it.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${TEST_VERSIONS_IMAGE:-ci-py}"
COMMIT=HEAD
SHARDS=""

usage() { sed -n '2,/^set -u/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//' >&2; exit 2; }
while getopts "c:j:h" opt; do
  case "$opt" in
    c) COMMIT=$OPTARG;;
    j) SHARDS=$OPTARG;;
    *) usage;;
  esac
done
shift $((OPTIND - 1))
[ $# -eq 0 ] && set -- 3.12 3.14
for v in "$@"; do
  case "$v" in
    3.[0-9]|3.[0-9][0-9]|3.[0-9]t|3.[0-9][0-9]t) ;;
    *) echo "not a Python version: $v (expected like 3.12 or 3.14t)" >&2; exit 2;;
  esac
done

command -v docker >/dev/null || { echo "docker is not installed" >&2; exit 2; }
docker info >/dev/null 2>&1 || { echo "docker is not running" >&2; exit 2; }
if [ -z "$SHARDS" ]; then
  n=$(docker info --format '{{.NCPU}}' 2>/dev/null); case "$n" in ''|*[!0-9]*) n=4;; esac
  SHARDS=$((n - 2)); [ "$SHARDS" -lt 1 ] && SHARDS=1; [ "$SHARDS" -gt 12 ] && SHARDS=12
fi
case "$SHARDS" in ''|*[!0-9]*|0) echo "-j takes a positive integer" >&2; exit 2;; esac

SHA=$(git -C "$HERE" rev-parse --verify --quiet "$COMMIT^{commit}") \
  || { echo "not a commit in this repository: $COMMIT" >&2; exit 2; }
SHORT=$(git -C "$HERE" rev-parse --short "$SHA")
if [ "$COMMIT" = HEAD ] && [ -n "$(git -C "$HERE" status --porcelain 2>/dev/null)" ]; then
  echo "note: the working tree has uncommitted changes; testing commit $SHORT without them" >&2
fi

LOGS="${TEST_VERSIONS_LOGS:-$HERE/build/test-versions}"
mkdir -p "$LOGS"; LOGS="$(cd "$LOGS" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/test-versions.XXXXXX")"
RUN_ID="test-versions-$$"
cleanup() {
  docker rm -f $(docker ps -aq --filter "name=^${RUN_ID}-") >/dev/null 2>&1
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# A clean clone of exactly that commit; the container gets it read-only.
git clone -q --no-hardlinks "$HERE" "$WORK/src" && git -C "$WORK/src" checkout -q --detach "$SHA" \
  || { echo "could not clone $SHORT" >&2; exit 1; }
chmod -R a+rX "$WORK"

ensure_image() {  # $1 = version
  docker image inspect "$IMAGE:$1" >/dev/null 2>&1 && return 0
  echo "building $IMAGE:$1 (first use) ..." >&2
  docker build -q -t "$IMAGE:$1" --build-arg "PY=$1" --build-arg "BASE=${1%t}" "$HERE/scripts/ci-image" \
    > "$LOGS/build-$1.log" 2>&1
}

FAILED=0
for v in "$@"; do
  out="$LOGS/$v"
  rm -rf "$out"; mkdir -p "$out"; chmod 777 "$out"
  start=$(date +%s)
  if ! ensure_image "$v"; then
    echo "FAIL: could not build $IMAGE:$v (see $LOGS/build-$v.log) [Python $v, commit $SHORT]"
    FAILED=1; continue
  fi
  # The log directory is mounted at the same path inside the container, so
  # the paths test_fast.sh prints are right on the host too.
  TMPFS=(); [ "${TEST_VERSIONS_TMPFS:-0}" = 1 ] && TMPFS=(--tmpfs /tmp:rw,exec,nosuid)
  docker run --rm --name "$RUN_ID-$v" -e TZ=UTC ${TMPFS[@]+"${TMPFS[@]}"} \
    -v "$WORK/src:/src:ro" -v "$out:$out" \
    -e "TEST_FAST_LOGS=$out/shards" -e "SHARDS=$SHARDS" \
    "$IMAGE:$v" bash -c '
      set -u
      cp -a /src "$HOME/work" && cd "$HOME/work" || exit 1
      python -m venv "$HOME/venv" && . "$HOME/venv/bin/activate" || exit 1
      python -c "import sys, sysconfig; print(sys.version); print(\"free-threaded build:\", bool(sysconfig.get_config_var(\"Py_GIL_DISABLED\")))"
      git --version; node --version
      # The same three installs as .github/workflows/tests.yml.
      python -m pip install -q --upgrade pip || exit 1
      python -m pip install -q -e ".[test]" || exit 1
      python -m pip install -q -e ".[test,exchange]" \
        || echo "WARNING: exchange extra did not install; exchange tests will skip"
      [ -f scripts/test_fast.sh ] || { echo "FAIL: this commit has no scripts/test_fast.sh"; exit 1; }
      PYTHON=python bash scripts/test_fast.sh "$SHARDS"
    ' > "$out/run.log" 2>&1
  rc=$?
  line=$(grep -E '^(OK|FAIL): ' "$out/run.log" | tail -1)
  [ -n "$line" ] || line="FAIL: no test result (container exit $rc; see $out/run.log)"
  case "$line" in OK:*) [ "$rc" -eq 0 ] || line="FAIL: container exit $rc after: $line";; esac
  case "$line" in OK:*) ;; *) FAILED=1;; esac
  pyver=$(grep -m1 -E '^3\.[0-9]+\.[0-9]+' "$out/run.log" | cut -d' ' -f1)
  kind=""; case "$v" in *t) kind=" free-threaded";; esac
  echo "$line [Python ${pyver:-$v}$kind, commit $SHORT, $(( $(date +%s) - start ))s in all]"
  grep -E '^WARNING: |^  (shard|ran) ' "$out/run.log" | sed 's/^ */  /' >&2
done
exit "$FAILED"
