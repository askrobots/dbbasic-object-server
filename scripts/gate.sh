#!/usr/bin/env bash
# The push gate: run the test lanes a change needs, and say which were skipped.
#
#   scripts/gate.sh [options]
#
#   --commit REF     the commit to gate (default: HEAD)
#   --base REF       what to compare with (default: the merge-base of the
#                    commit and github/main, else origin/main; with neither,
#                    --base is required)
#   --all            run every lane (before a release tag)
#   --with LANES     also run these optional lanes, comma-separated:
#                    3.14t linux replication, or 3.12 (for a docs-only change)
#   --keep-going     run the remaining lanes after one fails
#   --logs DIR       where the logs go (default: build/gate/<sha>/)
#   --allow-dirty    run although the working tree has uncommitted changes
#   --dry-run        print the plan and stop
#   --paths-from F   plan for the paths listed in file F (- for stdin), one
#                    per line, instead of a git diff; prints the plan and stops
#   --local          run every lane here, ignoring the runner config
#
# Lanes, in the order they start (the lanes run here run one after another: the
# suite lanes each use every CPU, and the Docker lanes share one build cache):
#
#   preflight    scripts/changelog_check.py and scripts/sync_app_docs.py --check:
#                the bookkeeping, in seconds, before the long lanes
#   fast         scripts/test_fast.sh: the whole suite, never a selection
#   replay       pytest -m conformance tests/test_platform_differential.py
#   3.12         scripts/test_versions.sh 3.12 (the oldest supported Python)
#   release      scripts/release_gate.sh all
#   3.14t        scripts/test_versions.sh 3.14t (free-threaded)
#   linux        scripts/test_linux_sandbox.sh all
#   replication  scripts/test_replication.sh
#
# preflight, fast, replay, 3.12 and release always run, except that 3.12 is skipped when
# every changed path is documentation (docs/, any *.md, the app-docs seed);
# --all or --with 3.12 runs it anyway. 3.14t, linux and replication run
# when a changed path matches a rule in scripts/gate_rules.tsv, the one place
# the rules are kept. CI runs Python 3.12, 3.14 and 3.14t on every push and is
# the backstop for what is skipped here.
#
# The plan is printed first: every lane with RUN or SKIP and the reason. The
# summary lists every lane with its result, exit status, time and log, then
# one line: `GATE: PASS <sha>` or `GATE: FAIL <sha> (lanes: ...)`. The exit
# status is 0 only if every lane that was to run passed.
#
# preflight, fast, replay and release test a working tree. When the commit is HEAD they
# run here; otherwise in a clean clone of the commit. The container lanes
# always make their own clean checkout of the commit.
#
# The whole run holds the heavy-job lock (scripts/heavy_lock.sh), so a gate and
# an agent's test suite never run at once; a dry run does not take it.
#
# Remote runners. The container lanes (3.12, 3.14t, linux, replication) can run
# on Linux machines reached over ssh, side by side with each other and with the
# lanes here, so the gate takes about as long as its slowest lane. The runners
# are named in a file outside the repository (GATE_RUNNERS, default
# ~/.config/dbbasic/gate-runners); without it every lane runs here, one after
# another, as before. The format:
#
#   runner NAME DESTINATION [SSH OPTIONS...]   e.g. runner big lab@ci-a.example -p 2222 -i ~/.ssh/ci_key
#   lane   LANE NAME                           e.g. lane 3.12 big
#   tmpdir NAME DIR                            per-lane temp dirs on that runner (default /dev/shm)
#   shards NAME N                              pytest processes per Python-version lane there
#                                              (default: scripts/test_versions.sh's own)
#
# A runner needs ssh with a key (BatchMode: nothing prompts), git, python3 and
# docker for that user. Before the lanes start, the gate copies
# scripts/gate_runner.sh there, checks git and docker, and pushes the commit
# under test (and HEAD, whose lane scripts drive it) into ~/gate-runs/repo.git;
# the runner refuses to run unless its checkout's HEAD is exactly that sha. A
# lane passes only if ssh exits 0 and the runner's last line says the lane
# exited 0 at that sha; a lost connection fails the lane, never passes it. A
# runner that is unreachable or misconfigured is not skipped: its lanes run
# here and the summary says why. The lane's logs are copied back into the same
# layout as a local run. With stop-on-first-failure, a failure stops the remote
# lanes still running; a lane already running here finishes.
#
# When the gate passes for a real commit (not --paths-from, not --allow-dirty
# with a dirty tree) it writes a marker named by the full sha, holding the
# summary, in <git common dir>/gate-pass/. scripts/gate_passed.sh <sha> checks
# for it; worktrees share the common dir, so any hook can ask.
#
# Runs under bash 3.2 (macOS) and on Linux. Needs git; the lanes need docker.
#
# Environment:
#   PYTHON                      interpreter for fast and replay (default: python3)
#   GATE_REPLICATION_SCENARIOS  scenarios for the replication lane (default: H0)
#   GATE_RUNNERS                the runner config (default: ~/.config/dbbasic/gate-runners;
#                               empty, or a file that does not exist: no runners)
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
RULES="$REPO/scripts/gate_rules.tsv"
PY="${PYTHON:-python3}"
TAB="$(printf '\t')"

# Order matters: cheap and most likely to fail first.
LANES="preflight fast replay 3.12 release 3.14t linux replication"
ALWAYS="preflight fast replay 3.12 release"
OPTIONAL="3.14t linux replication"

usage() { sed -n '2,/^set -u/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//' >&2; exit 2; }
die() { echo "gate: $*" >&2; exit 2; }

ORIG_ARGS=("$@")
COMMIT=HEAD BASE="" ALL=0 WITH="" KEEP_GOING=0 LOGS="" ALLOW_DIRTY=0 DRY=0 PATHS_FROM="" LOCAL_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --local) LOCAL_ONLY=1; shift;;
    --commit) [ $# -ge 2 ] || usage; COMMIT=$2; shift 2;;
    --base) [ $# -ge 2 ] || usage; BASE=$2; shift 2;;
    --all) ALL=1; shift;;
    --with) [ $# -ge 2 ] || usage; WITH="$WITH,$2"; shift 2;;
    --keep-going) KEEP_GOING=1; shift;;
    --logs) [ $# -ge 2 ] || usage; LOGS=$2; shift 2;;
    --allow-dirty) ALLOW_DIRTY=1; shift;;
    --dry-run) DRY=1; shift;;
    --paths-from) [ $# -ge 2 ] || usage; PATHS_FROM=$2; DRY=1; shift 2;;
    -h|--help) usage;;
    *) echo "gate: unknown argument: $1" >&2; usage;;
  esac
done

in_list() {   # in_list WORD LIST...
  local w="$1" x; shift
  for x in "$@"; do [ "$x" = "$w" ] && return 0; done
  return 1
}

# Take the heavy-job lock for the whole run (re-running this script inside it),
# unless we already hold it. A plan-only run does not wait for anyone.
GATE_LOCK="$(git -C "$REPO" rev-parse --git-common-dir)"
case "$GATE_LOCK" in /*) ;; *) GATE_LOCK="$REPO/$GATE_LOCK";; esac
GATE_LOCK="$(cd "$GATE_LOCK" && pwd)/gate-lock"
if [ "$DRY" != 1 ] && [ "${HEAVY_LOCK_HELD:-}" != "$GATE_LOCK" ]; then
  exec "$REPO/scripts/heavy_lock.sh" "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

WITH_LANES=""
for w in $(printf '%s' "$WITH" | tr ',' ' '); do
  # shellcheck disable=SC2086
  in_list "$w" $OPTIONAL 3.12 || die "--with takes any of: $OPTIONAL 3.12 (got: $w)"
  WITH_LANES="$WITH_LANES $w"
done
[ -f "$RULES" ] || die "the rules file is missing: $RULES"

# ---- per-lane state (no associative arrays in bash 3.2) ---------------------
var() { printf '%s' "$1" | tr -c 'A-Za-z0-9' '_'; }           # 3.14t -> 3_14t
setv() { eval "L_$(var "$1")_$2=\$3"; }                       # setv LANE FIELD VALUE
getv() { eval "printf '%s' \"\${L_$(var "$1")_$2:-}\""; }     # getv LANE FIELD

# ---- what changed -----------------------------------------------------------
SHORT="" BASE_NOTE="" DIRTY=0 HEAD_SHA="" SHA=""
CHANGED="$(mktemp "${TMPDIR:-/tmp}/gate-paths.XXXXXX")"
WORK=""
cleanup() { rm -f "$CHANGED"; [ -n "$WORK" ] && rm -rf "$WORK"; }
trap cleanup EXIT
trap 'exit 130' INT TERM

if [ -n "$PATHS_FROM" ]; then
  if [ "$PATHS_FROM" = - ]; then cat > "$CHANGED"; else
    [ -f "$PATHS_FROM" ] || die "no such file: $PATHS_FROM"
    cat "$PATHS_FROM" > "$CHANGED"
  fi
  SHORT="(paths)"
  BASE_NOTE="paths given with --paths-from"
else
  git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1 || die "$REPO is not a git checkout"
  SHA="$(git -C "$REPO" rev-parse --verify --quiet "$COMMIT^{commit}")" || die "not a commit: $COMMIT"
  SHORT="$(git -C "$REPO" rev-parse --short "$SHA")"
  HEAD_SHA="$(git -C "$REPO" rev-parse HEAD)"
  [ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ] && DIRTY=1

  if [ -z "$BASE" ]; then
    for ref in github/main origin/main; do
      if git -C "$REPO" rev-parse --verify --quiet "refs/remotes/$ref^{commit}" >/dev/null; then
        BASE="$ref"; break
      fi
    done
    [ -n "$BASE" ] || [ "$ALL" = 1 ] \
      || die "neither github/main nor origin/main exists here: name what to compare with, --base REF (or run everything with --all)"
  fi
  if [ -n "$BASE" ]; then
    git -C "$REPO" rev-parse --verify --quiet "$BASE^{commit}" >/dev/null || die "not a commit: --base $BASE"
    MB="$(git -C "$REPO" merge-base "$BASE" "$SHA")" || die "$BASE and $SHORT have no common ancestor: pick another --base"
    # --no-renames: a renamed file counts under its old path and its new one.
    git -C "$REPO" diff --name-only --no-renames "$MB" "$SHA" > "$CHANGED" || die "git diff failed"
    BASE_NOTE="since $(git -C "$REPO" rev-parse --short "$MB"), the merge-base with $BASE"
    if [ ! -s "$CHANGED" ] && [ "$ALL" != 1 ]; then
      die "nothing changed between $BASE and $SHORT, so there is nothing to choose lanes from: pick another --base, or run everything with --all"
    fi
  else
    BASE_NOTE="no base (--all)"
  fi
fi
NCHANGED="$(grep -c . "$CHANGED" || true)"

# ---- choose the lanes -------------------------------------------------------
# For each optional lane: the first changed path that matched one of its rules
# (and the rule), and how many changed paths matched in all.
for lane in $OPTIONAL all; do setv "$lane" hit ""; setv "$lane" count 0; done

match_rules() {
  local path glob lanes why lane seen n
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    seen=""
    while IFS="$TAB" read -r glob lanes why; do
      case "$glob" in ''|'#'*) continue;; esac
      # shellcheck disable=SC2254
      case "$path" in $glob) ;; *) continue;; esac
      for lane in $(printf '%s' "$lanes" | tr ',' ' '); do
        # shellcheck disable=SC2086
        in_list "$lane" $OPTIONAL all || die "$RULES: unknown lane '$lane' in the rule for $glob"
        # shellcheck disable=SC2086
        in_list "$lane" $seen && continue
        seen="$seen $lane"
        n="$(getv "$lane" count)"; setv "$lane" count $((n + 1))
        [ -z "$(getv "$lane" hit)" ] && setv "$lane" hit "$path matched $glob ($why)"
      done
    done < "$RULES"
  done < "$CHANGED"
}
match_rules

# Documentation only: every changed path is under docs/, a Markdown file, or
# the app-docs seed generated from them. Such a change cannot behave
# differently on another Python, so the 3.12 lane is skipped; fast and
# release still run, and CI still runs 3.12.
DOCS_ONLY=0
if [ "$NCHANGED" -gt 0 ]; then
  DOCS_ONLY=1
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    case "$path" in
      docs/*|*.md|packages/app-docs/seed/doc_pages.tsv) ;;
      *) DOCS_ONLY=0; break;;
    esac
  done < "$CHANGED"
fi

why_skipped() {
  case "$1" in
    3.14t) echo "no threading, lock, log, rotation, worker-pool, sandbox, records or journal path changed";;
    linux) echo "no sandbox, launcher, execution or worker path changed";;
    replication) echo "no replication, records, device-token, daemon, package, backup or harness path changed";;
  esac
}

more() {   # ", and N more paths" for a lane with several matches
  local n; n="$(getv "$1" count)"
  [ "$n" -gt 1 ] && printf ', and %d more' $((n - 1))
}

for lane in $LANES; do
  # shellcheck disable=SC2086
  if [ "$lane" = 3.12 ] && [ "$DOCS_ONLY" = 1 ] && [ "$ALL" != 1 ] && ! in_list "$lane" $WITH_LANES; then
    setv "$lane" plan SKIP; setv "$lane" reason "only documentation changed (docs/, *.md, the app-docs seed); CI still runs 3.12 (--with 3.12 to run it here)"
  elif in_list "$lane" $ALWAYS; then
    setv "$lane" plan RUN; setv "$lane" reason "always"
  elif [ "$ALL" = 1 ]; then
    setv "$lane" plan RUN; setv "$lane" reason "--all"
  elif in_list "$lane" $WITH_LANES; then
    setv "$lane" plan RUN; setv "$lane" reason "--with $lane"
  elif [ -n "$(getv all hit)" ]; then
    setv "$lane" plan RUN; setv "$lane" reason "everything runs: $(getv all hit)$(more all)"
  elif [ -n "$(getv "$lane" hit)" ]; then
    setv "$lane" plan RUN; setv "$lane" reason "$(getv "$lane" hit)$(more "$lane")"
  else
    setv "$lane" plan SKIP; setv "$lane" reason "$(why_skipped "$lane")"
  fi
done

dirty_note() {
  [ "$DIRTY" = 1 ] || return 0
  if [ "$SHA" = "$HEAD_SHA" ]; then
    echo "NOTE: the working tree has uncommitted changes (--allow-dirty): preflight, fast, replay and release tested the tree WITH them; the container lanes tested commit $SHORT without them"
  else
    echo "NOTE: the working tree has uncommitted changes (--allow-dirty); they were not tested: every lane used a clean checkout of $SHORT"
  fi
}

echo "gate: $SHORT, $NCHANGED changed paths ($BASE_NOTE)"
for lane in $LANES; do
  echo "$(getv "$lane" plan) $lane: $(getv "$lane" reason)"
done

# ---- where each lane runs ---------------------------------------------------
# Every planned lane gets `where`: a runner name, or empty for here. A lane the
# config sends to a runner it cannot use runs here with `fallback` set to why.
REMOTE_OK="3.12 3.14t linux replication"
RUNNERS_FILE="${GATE_RUNNERS-$HOME/.config/dbbasic/gate-runners}"
RUNNER_NAMES="" CONFIG_ERR=""
rget() { eval "printf '%s' \"\${R_$(var "$1")_$2:-}\""; }      # rget RUNNER FIELD
rset() { eval "R_$(var "$1")_$2=\$3"; }

read_runners() {
  local n=0 kw a b rest
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    set -f; read -r kw a b rest <<EOF
$line
EOF
    set +f
    case "$kw" in
      ''|'#'*) continue;;
      runner)
        # Only [A-Za-z0-9_]: names become variable names, and "a-b" and "a_b"
        # would otherwise share one runner's settings.
        case "$a" in ''|*[!A-Za-z0-9_]*) CONFIG_ERR="$RUNNERS_FILE line $n: a runner name is letters, digits and _ (got: ${a:-nothing})"; return;; esac
        [ -n "$b" ] || { CONFIG_ERR="$RUNNERS_FILE line $n: runner $a has no ssh destination"; return; }
        case "$b" in -*) CONFIG_ERR="$RUNNERS_FILE line $n: runner $a: the destination may not start with - (got: $b)"; return;; esac
        # shellcheck disable=SC2086
        in_list "$a" $RUNNER_NAMES && { CONFIG_ERR="$RUNNERS_FILE line $n: runner $a is named twice"; return; }
        RUNNER_NAMES="$RUNNER_NAMES $a"
        rset "$a" dest "$b"; rset "$a" opts "$rest";;
      lane)
        # shellcheck disable=SC2086
        in_list "$a" $LANES || { CONFIG_ERR="$RUNNERS_FILE line $n: no such lane: ${a:-nothing}"; return; }
        [ -n "$b" ] && [ -z "$rest" ] || { CONFIG_ERR="$RUNNERS_FILE line $n: expected: lane LANE RUNNER"; return; }
        setv "$a" want "$b"; setv "$a" wantline "$n";;
      tmpdir)
        [ -n "$a" ] && [ -n "$b" ] && [ -z "$rest" ] || { CONFIG_ERR="$RUNNERS_FILE line $n: expected: tmpdir RUNNER DIR"; return; }
        case "$b" in /*) ;; *) CONFIG_ERR="$RUNNERS_FILE line $n: tmpdir must be an absolute path"; return;; esac
        case "$b" in *[!A-Za-z0-9/._-]*) CONFIG_ERR="$RUNNERS_FILE line $n: tmpdir may hold only letters, digits and / . _ -"; return;; esac
        rset "$a" tmpdir "$b";;
      shards)
        case "$b" in ''|*[!0-9]*|0) CONFIG_ERR="$RUNNERS_FILE line $n: expected: shards RUNNER N (a positive integer)"; return;; esac
        [ -n "$a" ] && [ -z "$rest" ] || { CONFIG_ERR="$RUNNERS_FILE line $n: expected: shards RUNNER N"; return; }
        rset "$a" shards "$b";;
      *) CONFIG_ERR="$RUNNERS_FILE line $n: unknown keyword '$kw' (expected runner, lane, tmpdir or shards)"; return;;
    esac
  done < "$RUNNERS_FILE"
}

USE_RUNNERS=0
if [ "$LOCAL_ONLY" != 1 ] && [ -n "$RUNNERS_FILE" ] && [ -f "$RUNNERS_FILE" ]; then
  USE_RUNNERS=1
  read_runners
fi
for lane in $LANES; do
  setv "$lane" where ""
  [ "$USE_RUNNERS" = 1 ] && [ "$(getv "$lane" plan)" = RUN ] || continue
  want="$(getv "$lane" want)"
  if [ -n "$CONFIG_ERR" ]; then
    # shellcheck disable=SC2086
    in_list "$lane" $REMOTE_OK || continue
    setv "$lane" fallback "the runner config is broken: $CONFIG_ERR"
  elif [ -z "$want" ]; then
    continue                                    # not sent anywhere: runs here, as always
  elif [ "$lane" = replication ] && case "${GATE_REPLICATION_SCENARIOS:-H0}" in *[!A-Za-z0-9\ ]*) true;; *) false;; esac; then
    setv "$lane" fallback "GATE_REPLICATION_SCENARIOS holds characters other than letters, digits and spaces"
  elif ! in_list "$lane" $REMOTE_OK; then
    setv "$lane" fallback "$RUNNERS_FILE line $(getv "$lane" wantline): only $REMOTE_OK can run on a runner"
  # shellcheck disable=SC2086
  elif ! in_list "$want" $RUNNER_NAMES; then
    setv "$lane" fallback "$RUNNERS_FILE line $(getv "$lane" wantline): no runner named $want"
  else
    setv "$lane" where "$want"
  fi
done
USED_RUNNERS=""
for lane in $LANES; do
  r="$(getv "$lane" where)"
  # shellcheck disable=SC2086
  [ -n "$r" ] && ! in_list "$r" $USED_RUNNERS && USED_RUNNERS="$USED_RUNNERS $r"
done

placement() {   # the where-lines, for the plan and the summary
  local lane r fb
  for lane in $LANES; do
    [ "$(getv "$lane" plan)" = RUN ] || continue
    r="$(getv "$lane" where)"; fb="$(getv "$lane" fallback)"
    if [ -n "$r" ]; then echo "gate: $lane $1 on runner $r"
    elif [ -n "$fb" ]; then echo "gate: FALLBACK: $lane $2 here, not on a runner: $fb"
    fi
  done
}
if [ "$DRY" = 1 ]; then
  placement "would run" "would run"
  [ -n "$USED_RUNNERS" ] && echo "gate: (a dry run does not contact the runners)"
  [ "$DIRTY" = 1 ] && echo "note: the working tree has uncommitted changes; a real run needs --allow-dirty"
  exit 0
fi
if [ "$DIRTY" = 1 ] && [ "$ALLOW_DIRTY" != 1 ]; then
  die "the working tree has uncommitted changes: commit or stash them, or pass --allow-dirty"
fi

# ---- run --------------------------------------------------------------------
[ -n "$LOGS" ] || LOGS="$REPO/build/gate/$SHORT"
mkdir -p "$LOGS" || die "cannot create $LOGS"
LOGS="$(cd "$LOGS" && pwd)"

# Where fast, replay and release run: here when the commit is HEAD, otherwise
# a clean clone that borrows this repository's objects.
SRC="$REPO"
if [ "$SHA" != "$HEAD_SHA" ]; then
  WORK="$(mktemp -d "${TMPDIR:-/tmp}/gate.XXXXXX")"
  git clone -q --shared --no-checkout "$REPO" "$WORK/src" \
    && git -C "$WORK/src" -c advice.detachedHead=false checkout -q --detach "$SHA" \
    || die "could not check out $SHORT"
  SRC="$WORK/src"
  echo "gate: $SHORT is not HEAD: preflight, fast, replay and release run in a clean clone of it"
fi

run_lane() {   # the lane's command; output goes to its log
  case "$1" in
    preflight) cd "$SRC" && "$PY" scripts/changelog_check.py --repo "$SRC" \
      && "$PY" scripts/sync_app_docs.py --check;;
    fast) cd "$SRC" && PYTHON="$PY" TEST_FAST_LOGS="$LOGS/fast" scripts/test_fast.sh;;
    replay) cd "$SRC" && TZ=UTC "$PY" -m pytest -q -p no:cacheprovider -m conformance tests/test_platform_differential.py;;
    release) cd "$SRC" && scripts/release_gate.sh all;;
    3.12|3.14t) TEST_VERSIONS_LOGS="$LOGS/versions" "$REPO/scripts/test_versions.sh" -c "$SHA" "$1";;
    linux) LINUX_SANDBOX_COMMIT="$SHA" LINUX_SANDBOX_LOGS="$LOGS/linux" "$REPO/scripts/test_linux_sandbox.sh" all;;
    replication)
      # shellcheck disable=SC2086
      REPL_HARNESS_COMMIT="$SHA" REPL_HARNESS_LOGS="$LOGS/replication" \
        "$REPO/scripts/test_replication.sh" ${GATE_REPLICATION_SCENARIOS:-H0};;
  esac
}

fmt_time() { printf '%dm%02ds' $(($1 / 60)) $(($1 % 60)); }

# ---- remote lanes -----------------------------------------------------------
STATE="$(mktemp -d "${TMPDIR:-/tmp}/gate-state.XXXXXX")" || die "cannot make a temp dir"
RUN_ID="$(date +%Y%m%d%H%M%S)-$$"
SSH_BASE="-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"

ssh_args() {   # the runner's ssh options, one per line, a leading ~/ expanded
  local w
  set -f
  # shellcheck disable=SC2086
  for w in $SSH_BASE $(rget "$1" opts); do
    case "$w" in "~/"*) w="$HOME/${w#\~/}";; esac
    printf '%s\n' "$w"
  done
  set +f
}
ssh_to() {   # ssh_to RUNNER [-n] COMMAND: run COMMAND on the runner (-n: stdin from /dev/null)
  local r="$1" a=() w; shift
  while IFS= read -r w; do a+=("$w"); done <<EOF
$(ssh_args "$r")
EOF
  [ "${1:-}" = -n ] && { a+=(-n); shift; }
  ssh "${a[@]}" -- "$(rget "$r" dest)" "$@"
}
RDIR() { printf 'gate-runs/run-%s' "$RUN_ID"; }
# What a runner sends is printed here only without control characters (an
# escape sequence in a log could rewrite the terminal); tab and newline stay.
clean_text() { LC_ALL=C tr -d '\000-\010\013-\037\177'; }

setup_runner() {   # copy the runner script, check git and docker, push the commits
  local r="$1" out rc
  out="$(ssh_to "$r" "mkdir -p $(RDIR) && cat > $(RDIR)/gate_runner.sh && bash $(RDIR)/gate_runner.sh probe && bash $(RDIR)/gate_runner.sh prepare $RUN_ID" \
         < "$REPO/scripts/gate_runner.sh" 2>&1)"; rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "$(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | tail -1 | clean_text) (ssh exit $rc)"
    return 1
  fi
  # git runs GIT_SSH_COMMAND through sh: each option is quoted, so the push
  # and ssh_to pass ssh the same words. Only this run's refs are written: two
  # gates pushing one shared ref at once could fail to lock it.
  local cmd="ssh" w
  while IFS= read -r w; do cmd="$cmd $(printf '%q' "$w")"; done <<EOF
$(ssh_args "$r")
EOF
  out="$(GIT_SSH_COMMAND="$cmd" \
         git -C "$REPO" push -q "$(rget "$r" dest):gate-runs/repo.git" \
           "+$SHA:refs/gate/runs/$RUN_ID/commit" "+$HEAD_SHA:refs/gate/runs/$RUN_ID/harness" 2>&1)" || {
    echo "could not push $SHORT to it: $(printf '%s\n' "$out" | grep -v '^[[:space:]]*$' | head -1 | clean_text)"
    return 1
  }
}

remote_lane() {   # remote_lane LANE: runs in the background, output to the lane's log
  local lane="$1" r tmp rc shards
  r="$(getv "$lane" where)"
  tmp="$(rget "$r" tmpdir)"; [ -n "$tmp" ] || tmp=/dev/shm
  shards="$(rget "$r" shards)"; [ -n "$shards" ] || shards=-
  # shellcheck disable=SC2086
  ssh_to "$r" -n "exec bash $(RDIR)/gate_runner.sh run $RUN_ID $lane $SHA $HEAD_SHA $tmp $shards $(
    [ "$lane" = replication ] && echo ${GATE_REPLICATION_SCENARIOS:-H0})" &
  echo $! > "$STATE/$lane.ssh"
  wait $!; rc=$?
  # The lane's own log directories, into the same layout as a local run. The
  # runner is not trusted with this disk: the archive lands in a file, and
  # scripts/gate_take_logs.py refuses it whole if any entry is not a plain
  # directory or file within what the lane writes (a symlink there would let
  # the gate's next write to that name land anywhere). A refused archive
  # fails the lane; an archive that could not be fetched is noted (after the
  # runner's last line) and the lane keeps the runner's verdict.
  local tops
  case "$lane" in
    3.12|3.14t) tops="versions/$lane,versions/build-$lane.log";;
    *) tops="$lane";;
  esac
  if ! ssh_to "$r" -n "bash $(RDIR)/gate_runner.sh logs $RUN_ID $lane" > "$STATE/$lane.tar" 2>"$STATE/$lane.fetch"; then
    echo "gate: could not copy the lane's log directories back from runner $r: $(tail -1 "$STATE/$lane.fetch" | clean_text)"
  elif ! python3 "$REPO/scripts/gate_take_logs.py" "$STATE/$lane.tar" "$LOGS" "$tops" > "$STATE/$lane.badlogs" 2>&1; then
    echo "gate: $(clean_text < "$STATE/$lane.badlogs" | tail -1)"
    return 1
  fi
  rm -f "$STATE/$lane.badlogs" "$STATE/$lane.tar"
  return "$rc"
}

# Is a remote lane's result real? ssh's exit status, checked against the last
# line the runner prints; anything else (a lost connection, a cut-off log) fails.
remote_verdict() {   # remote_verdict LANE RC: prints the exit status to record, and a reason when it is not a pass
  local lane="$1" rc="$2" log last want
  log="$(getv "$lane" log)"
  last="$(grep '^gate-runner: [^ ]* exit [0-9]* at ' "$log" | tail -1)"
  want="gate-runner: $lane exit 0 at $SHA"
  if [ -s "$STATE/$lane.badlogs" ]; then
    echo "1 $(clean_text < "$STATE/$lane.badlogs" | tail -1)"; return
  fi
  if [ "$rc" -eq 0 ] && [ "$last" = "$want" ]; then echo 0; return; fi
  if [ "$rc" -eq 0 ]; then
    echo "1 ssh exited 0, but the runner's last line was not '$want' (${last:-no such line}): not a pass"
  elif [ -z "$last" ] && [ "$rc" -eq 255 ]; then
    echo "255 lost the connection to runner $(getv "$lane" where) (ssh exit 255) before the lane finished"
  elif [ -z "$last" ]; then
    echo "$rc the runner never reported the lane's end (ssh exit $rc)"
  else
    echo "$rc"
  fi
}

stop_remote() {   # stop a remote lane: ssh goes, the runner's watchdog stops the lane
  local pid
  pid="$(cat "$STATE/$1.ssh" 2>/dev/null)"
  [ -n "$pid" ] && kill_tree "$pid"
}

kill_tree() {   # TERM a process and everything under it, children first (without pgrep: only the process)
  local c
  for c in $(pgrep -P "$1" 2>/dev/null); do kill_tree "$c"; done
  kill -TERM "$1" 2>/dev/null
}

on_exit() {   # on any exit, a signal included: nothing of this run keeps running
  local lane r
  for lane in $LANES; do
    [ "$(getv "$lane" state)" = running ] || continue
    if [ -n "$(getv "$lane" where)" ]; then stop_remote "$lane"; else kill_tree "$(getv "$lane" pid)"; fi
  done
  for r in $READY_RUNNERS; do
    ssh_to "$r" -n "bash $(RDIR)/gate_runner.sh clean $RUN_ID" >/dev/null 2>&1
  done
  rm -rf "$STATE"
  cleanup
}
READY_RUNNERS=""
trap on_exit EXIT

# Set the runners up, side by side; a runner that fails sends its lanes here.
for r in $USED_RUNNERS; do
  ( setup_runner "$r" > "$STATE/runner-$r.why" 2>&1; echo $? > "$STATE/runner-$r.rc" ) &
done
wait
for r in $USED_RUNNERS; do
  if [ "$(cat "$STATE/runner-$r.rc" 2>/dev/null)" = 0 ]; then
    READY_RUNNERS="$READY_RUNNERS $r"
  else
    why="$(tail -1 "$STATE/runner-$r.why" 2>/dev/null)"
    for lane in $LANES; do
      if [ "$(getv "$lane" where)" = "$r" ]; then
        setv "$lane" where ""
        setv "$lane" fallback "runner $r ($(rget "$r" dest)) could not be used: ${why:-no reason given}"
      fi
    done
  fi
done
placement "runs" "runs"

# ---- the lanes --------------------------------------------------------------
# preflight runs first and alone. Then the remote lanes all start, and the
# lanes here run one after another beside them. A lane's subshell writes its
# exit status to $STATE/<lane>.rc when it ends; the loop below polls for it.
start_lane() {
  local lane="$1" log="$LOGS/$1.log" r
  r="$(getv "$lane" where)"
  setv "$lane" log "$log"; setv "$lane" start "$(date +%s)"; setv "$lane" state running
  if [ -n "$r" ]; then
    echo "gate: running $lane on runner $r (log: $log)"
    ( remote_lane "$lane" > "$log" 2>&1 < /dev/null; echo $? > "$STATE/$lane.rc" ) &
  else
    echo "gate: running $lane (log: $log)"
    ( ( run_lane "$lane" ) > "$log" 2>&1 < /dev/null; echo $? > "$STATE/$lane.rc" ) &
  fi
  setv "$lane" pid $!
}

last_line() {   # the lane's last line, the runner's own report left out
  grep -v '^[[:space:]]*$' "$1" | grep -v '^gate-runner: ' | grep -v '^gate: could not copy' | tail -1 | clean_text
}

end_lane() {   # end_lane LANE RC
  local lane="$1" rc="$2" log why="" v tmp
  log="$(getv "$lane" log)"
  setv "$lane" state done
  setv "$lane" secs $(($(date +%s) - $(getv "$lane" start)))
  if [ -n "$(getv "$lane" where)" ]; then
    # The runner's paths for the lane's log directories, as they are here.
    tmp="$(mktemp "$STATE/$lane.log.XXXXXX")" \
      && sed "s|[^ ]*/gate-runs/run-$RUN_ID/$lane/logs|$LOGS|g" "$log" > "$tmp" && mv "$tmp" "$log"
    v="$(remote_verdict "$lane" "$rc")"
    rc="${v%% *}"; [ "$v" = "$rc" ] || why="${v#* }"
  fi
  setv "$lane" rc "$rc"
  if [ -n "$(getv "$lane" stopped)" ]; then
    setv "$lane" result STOPPED
    echo "gate: $lane stopped after $STOPPED failed ($(fmt_time "$(getv "$lane" secs)"))"
  elif [ "$rc" -eq 0 ]; then
    setv "$lane" result PASS
    echo "gate: $lane passed in $(fmt_time "$(getv "$lane" secs)")$( [ -n "$(getv "$lane" where)" ] && echo " on runner $(getv "$lane" where)"): $(last_line "$log")"
  else
    setv "$lane" result FAIL
    echo "gate: $lane FAILED (exit $rc) in $(fmt_time "$(getv "$lane" secs)")$( [ -n "$(getv "$lane" where)" ] && echo " on runner $(getv "$lane" where)"); the end of $log:"
    tail -15 "$log" | clean_text | sed 's/^/    /'
    [ -n "$why" ] && echo "    gate: $why"
    if [ "$KEEP_GOING" != 1 ] && [ -z "$STOPPED" ]; then
      STOPPED="$lane"
      for other in $LANES; do
        if [ "$(getv "$other" state)" = running ] && [ -n "$(getv "$other" where)" ]; then
          setv "$other" stopped 1; stop_remote "$other"
        fi
      done
    fi
  fi
}

STOPPED=""
GATE_START=$(date +%s)
LOCAL_QUEUE="" REMOTE_QUEUE=""
for lane in $LANES; do
  [ "$(getv "$lane" plan)" = RUN ] || continue
  if [ -n "$(getv "$lane" where)" ]; then REMOTE_QUEUE="$REMOTE_QUEUE $lane"; else LOCAL_QUEUE="$LOCAL_QUEUE $lane"; fi
done
LOCAL_RUNNING=""
while :; do
  # Collect the lanes that ended.
  busy=0
  for lane in $LANES; do
    [ "$(getv "$lane" state)" = running ] || continue
    if [ -s "$STATE/$lane.rc" ]; then
      end_lane "$lane" "$(cat "$STATE/$lane.rc")"
      [ "$lane" = "$LOCAL_RUNNING" ] && LOCAL_RUNNING=""
    else
      busy=1
    fi
  done
  # Start what may start. The remote lanes wait for preflight.
  if [ -z "$STOPPED" ]; then
    pre="$(getv preflight state)"
    if [ -n "$REMOTE_QUEUE" ] && { [ "$pre" = done ] || [ "$(getv preflight plan)" != RUN ]; }; then
      for lane in $REMOTE_QUEUE; do start_lane "$lane"; done
      REMOTE_QUEUE=""; busy=1
    fi
    if [ -z "$LOCAL_RUNNING" ] && [ -n "$LOCAL_QUEUE" ]; then
      # shellcheck disable=SC2086
      set -- $LOCAL_QUEUE; LOCAL_RUNNING=$1; shift; LOCAL_QUEUE="$*"
      start_lane "$LOCAL_RUNNING"; busy=1
    fi
  fi
  [ "$busy" = 1 ] || break
  sleep 0.2
done
FAILED=""
for lane in $LANES; do
  [ "$(getv "$lane" plan)" = RUN ] || continue
  [ -n "$(getv "$lane" result)" ] || setv "$lane" result NOT-RUN
  [ "$(getv "$lane" result)" = PASS ] || FAILED="$FAILED $lane"
done

summary() {
  local lane plan result where
  echo
  echo "gate summary for $SHORT ($NCHANGED changed paths $BASE_NOTE; total $(fmt_time $(($(date +%s) - GATE_START))))"
  printf '%-12s %-5s %-8s %-5s %-7s %s\n' lane plan result exit time log
  for lane in $LANES; do
    plan="$(getv "$lane" plan)"; result="$(getv "$lane" result)"
    where="$(getv "$lane" where)"; [ -n "$where" ] && where=" (runner $where)"
    if [ "$plan" = SKIP ]; then
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" SKIP - - - "$(getv "$lane" reason)"
    elif [ "$result" = NOT-RUN ]; then
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" RUN NOT-RUN - - "stopped after $STOPPED failed (--keep-going runs the rest)"
    elif [ "$result" = STOPPED ]; then
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" RUN STOPPED - "$(fmt_time "$(getv "$lane" secs)")" \
        "$(getv "$lane" log)$where: stopped after $STOPPED failed (--keep-going runs the rest)"
    else
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" RUN "$result" "$(getv "$lane" rc)" \
        "$(fmt_time "$(getv "$lane" secs)")" "$(getv "$lane" log)$where"
    fi
  done
  for lane in $LANES; do
    [ "$(getv "$lane" plan)" = RUN ] && [ -n "$(getv "$lane" fallback)" ] \
      && echo "FALLBACK: $lane ran here, not on a runner: $(getv "$lane" fallback)"
  done
  dirty_note
  if [ -z "$FAILED" ]; then
    echo "GATE: PASS $SHORT"
  else
    echo "GATE: FAIL $SHORT (lanes:$FAILED)"
  fi
}
summary | tee "$LOGS/summary.txt"
if [ -z "$FAILED" ]; then
  # The pass marker: only for a real commit, tested as it is.
  if [ -z "$PATHS_FROM" ] && ! { [ "$DIRTY" = 1 ] && [ "$ALLOW_DIRTY" = 1 ]; }; then
    MARK="$(git -C "$REPO" rev-parse --git-common-dir)"
    case "$MARK" in /*) ;; *) MARK="$REPO/$MARK";; esac
    mkdir -p "$MARK/gate-pass" && cp "$LOGS/summary.txt" "$MARK/gate-pass/$SHA" \
      || echo "gate: could not write the pass marker in $MARK/gate-pass" >&2
  fi
  exit 0
fi
exit 1
