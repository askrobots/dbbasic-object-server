#!/usr/bin/env bash
# The runner side of a remote gate lane. scripts/gate.sh copies this file to a
# runner and calls it over ssh; it is not meant to be run by hand.
#
#   gate_runner.sh probe
#   gate_runner.sh prepare RUN_ID
#   gate_runner.sh run RUN_ID LANE SHA HARNESS_SHA TMPBASE SHARDS [SCENARIOS...]
#   gate_runner.sh clean RUN_ID
#
# Everything lives under ~/gate-runs/ on the runner: repo.git (a bare mirror
# the gate pushes the commit to, kept between runs as an object cache) and one
# directory per run, run-<RUN_ID>/, removed by `clean`. Per-lane temp files go
# under TMPBASE (the gate passes /dev/shm by default: the runners' disks are slow
# at fsync and the suite fsyncs a lot). Run directories and temp directories
# older than 12 hours are pruned by `prepare`, so a gate that was killed before
# it could clean up leaves nothing behind for long. When TMPBASE is under
# /dev/shm, the containers' /tmp is a RAM disk too (TEST_VERSIONS_TMPFS,
# LINUX_SANDBOX_TMPFS).
#
# `run` checks out SHA (the commit under test) and HARNESS_SHA (the commit
# whose lane scripts drive it: the gate's own HEAD, as when the lane runs
# locally), refuses unless each checkout's HEAD is exactly that full sha, runs
# the lane, and prints as its LAST line
#
#   gate-runner: LANE exit RC at SHA
#
# The gate passes a remote lane only when ssh exited 0 AND that line says exit
# 0 for the right sha: a lost connection, a killed runner or a truncated log
# can never read as a pass. If the ssh session goes away while the lane runs
# (the gate was stopped, or stopped the lane), the lane's process group is sent
# TERM, so its own cleanup removes its containers.
set -u
GR="$HOME/gate-runs"
BARE="$GR/repo.git"
PRUNE_MIN=720

die() { echo "gate-runner: $*" >&2; exit 2; }
valid_id() { case "$1" in ''|*[!A-Za-z0-9._-]*) die "bad run id: $1";; esac; }

cmd="${1:-}"; shift || true
case "$cmd" in
  probe)
    command -v git >/dev/null || die "git is not installed"
    command -v docker >/dev/null || die "docker is not installed"
    docker info >/dev/null 2>&1 || die "docker is not running, or this user may not use it"
    command -v python3 >/dev/null || die "python3 is not installed"
    echo "gate-runner: ok"
    ;;

  prepare)
    valid_id "${1:-}"
    mkdir -p "$GR" || die "cannot create $GR"
    [ -d "$BARE" ] || git init -q --bare "$BARE" || die "cannot create $BARE"
    # Prune what killed runs left behind, and the refs that pointed at them.
    find "$GR" -mindepth 1 -maxdepth 1 -name 'run-*' -mmin +"$PRUNE_MIN" -exec rm -rf {} + 2>/dev/null
    for t in /dev/shm /tmp; do
      find "$t" -mindepth 1 -maxdepth 1 -user "$(id -u)" -name 'gate-run-*' -mmin +"$PRUNE_MIN" -exec rm -rf {} + 2>/dev/null
    done
    git -C "$BARE" update-ref -d refs/gate/last 2>/dev/null   # an earlier version's shared ref
    git -C "$BARE" for-each-ref --format='%(refname)' refs/gate/runs/ | while read -r ref; do
      id="${ref#refs/gate/runs/}"; id="${id%%/*}"
      [ -d "$GR/run-$id" ] || git -C "$BARE" update-ref -d "$ref"
    done
    mkdir -p "$GR/run-$1" || die "cannot create $GR/run-$1"
    echo "gate-runner: prepared run-$1"
    ;;

  run)
    [ $# -ge 6 ] || die "usage: run RUN_ID LANE SHA HARNESS_SHA TMPBASE SHARDS [SCENARIOS...]"
    ID=$1 LANE=$2 SHA=$3 HSHA=$4 TMPBASE=$5 SHARDS=$6; shift 6
    JOBS=(); case "$SHARDS" in -) ;; *[!0-9]*|0) die "bad shard count: $SHARDS";; *) JOBS=(-j "$SHARDS");; esac
    valid_id "$ID"
    case "$LANE" in 3.12|3.14t|linux|replication) ;; *) die "not a remote lane: $LANE";; esac
    R="$GR/run-$ID"
    [ -d "$R" ] || die "no run directory $R (prepare was not run)"
    L="$R/$LANE"
    rm -rf "$L"; mkdir -p "$L/logs" || die "cannot create $L"
    [ -d "$TMPBASE" ] && [ -w "$TMPBASE" ] || TMPBASE=/tmp
    T="$TMPBASE/gate-run-$ID-$LANE"

    finish() {   # the last line, always
      echo "gate-runner: $LANE exit $1 at $SHA"
      exit "$1"
    }
    checkout() {   # checkout DIR SHA: a full clone of the mirror, HEAD verified
      local dir=$1 want=$2 got out
      # (the mirror has no branches, so a successful clone warns that it is
      # empty: its output is shown only when it fails)
      out="$(git clone -q --no-checkout "$BARE" "$dir" 2>&1)" || { echo "$out"; return 1; }
      git -C "$dir" -c advice.detachedHead=false checkout -q --detach "$want" 2>&1
      got="$(git -C "$dir" rev-parse HEAD 2>/dev/null)"
      if [ "$got" != "$want" ]; then
        echo "gate-runner: REFUSED: the checkout's HEAD is ${got:-nothing}, not $want"
        return 1
      fi
    }
    checkout "$L/src" "$SHA" || finish 3
    if [ "$HSHA" = "$SHA" ]; then
      H="$L/src"
    else
      checkout "$L/harness" "$HSHA" || finish 3
      H="$L/harness"
      echo "gate-runner: lane scripts from $HSHA, testing $SHA"
    fi
    echo "gate-runner: $LANE at $SHA, $(nproc 2>/dev/null || echo some) CPUs, temp in $T"

    rm -rf "$T"; mkdir -p "$T" || finish 2
    # Temp in RAM (the default, /dev/shm): the containers' /tmp is a RAM disk too.
    RAM=0; case "$TMPBASE" in /dev/shm|/dev/shm/*) RAM=1;; esac
    # The lane, in its own process group so it can be stopped as a whole. These
    # are the same commands as run_lane in scripts/gate.sh.
    cd "$H" || finish 2
    # setsid (util-linux) makes the group; without it, only the lane's own
    # process is stopped.
    SETSID=setsid; command -v setsid >/dev/null || SETSID=""
    case "$LANE" in
      3.12|3.14t)
        $SETSID env TMPDIR="$T" TEST_VERSIONS_TMPFS="$RAM" TEST_VERSIONS_LOGS="$L/logs/versions" \
          scripts/test_versions.sh ${JOBS[@]+"${JOBS[@]}"} -c "$SHA" "$LANE" & ;;
      linux)
        $SETSID env TMPDIR="$T" LINUX_SANDBOX_TMPFS="$RAM" LINUX_SANDBOX_COMMIT="$SHA" LINUX_SANDBOX_LOGS="$L/logs/linux" \
          scripts/test_linux_sandbox.sh all & ;;
      replication)
        $SETSID env TMPDIR="$T" REPL_HARNESS_COMMIT="$SHA" REPL_HARNESS_LOGS="$L/logs/replication" \
          scripts/test_replication.sh "${@:-H0}" & ;;
    esac
    pid=$!
    parent="$(ps -o ppid= -p $$ | tr -d ' ')"
    lost=0
    while kill -0 "$pid" 2>/dev/null; do
      # The ssh session went away: this process was re-parented.
      if [ "$(ps -o ppid= -p $$ | tr -d ' ')" != "$parent" ]; then
        lost=1
        group="-$pid"; [ -n "$SETSID" ] || group="$pid"
        kill -TERM -- "$group" 2>/dev/null
        for _ in $(seq 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
        kill -KILL -- "$group" 2>/dev/null
        break
      fi
      sleep 1
    done
    wait "$pid"; rc=$?
    [ "$lost" = 1 ] && [ "$rc" -eq 0 ] && rc=1
    cd "$R" && rm -rf "$L/src" "$L/harness" "$T"
    finish "$rc"
    ;;

  logs)   # logs RUN_ID LANE: a tar of the lane's log directory on stdout
    valid_id "${1:-}"
    tar -C "$GR/run-$1/${2:?lane}/logs" -cf - .
    ;;

  clean)
    valid_id "${1:-}"
    rm -rf "$GR/run-$1"
    for ref in commit harness; do git -C "$BARE" update-ref -d "refs/gate/runs/$1/$ref" 2>/dev/null; done
    git -C "$BARE" gc --auto --quiet 2>/dev/null
    echo "gate-runner: cleaned run-$1"
    ;;

  *) die "usage: gate_runner.sh probe|prepare|run|logs|clean ...";;
esac
