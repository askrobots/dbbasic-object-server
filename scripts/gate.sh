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
#
# Lanes, in the order they run (one after another: the suite lanes each use
# every CPU, and the Docker lanes share one build cache):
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
COMMIT=HEAD BASE="" ALL=0 WITH="" KEEP_GOING=0 LOGS="" ALLOW_DIRTY=0 DRY=0 PATHS_FROM=""
while [ $# -gt 0 ]; do
  case "$1" in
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

if [ "$DRY" = 1 ]; then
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

FAILED="" STOPPED=""
GATE_START=$(date +%s)
for lane in $LANES; do
  [ "$(getv "$lane" plan)" = RUN ] || continue
  if [ -n "$STOPPED" ]; then
    setv "$lane" result "NOT-RUN"; FAILED="$FAILED $lane"
    continue
  fi
  log="$LOGS/$lane.log"
  setv "$lane" log "$log"
  echo "gate: running $lane (log: $log)"
  start=$(date +%s)
  ( run_lane "$lane" ) > "$log" 2>&1 < /dev/null
  rc=$?
  setv "$lane" rc "$rc"; setv "$lane" secs $(($(date +%s) - start))
  if [ "$rc" -eq 0 ]; then
    setv "$lane" result PASS
    echo "gate: $lane passed in $(fmt_time "$(getv "$lane" secs)"): $(grep -v '^[[:space:]]*$' "$log" | tail -1)"
  else
    setv "$lane" result FAIL; FAILED="$FAILED $lane"
    echo "gate: $lane FAILED (exit $rc) in $(fmt_time "$(getv "$lane" secs)"); the end of $log:"
    tail -15 "$log" | sed 's/^/    /'
    [ "$KEEP_GOING" = 1 ] || STOPPED="$lane"
  fi
done

summary() {
  local lane plan result
  echo
  echo "gate summary for $SHORT ($NCHANGED changed paths $BASE_NOTE; total $(fmt_time $(($(date +%s) - GATE_START))))"
  printf '%-12s %-5s %-8s %-5s %-7s %s\n' lane plan result exit time log
  for lane in $LANES; do
    plan="$(getv "$lane" plan)"; result="$(getv "$lane" result)"
    if [ "$plan" = SKIP ]; then
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" SKIP - - - "$(getv "$lane" reason)"
    elif [ "$result" = NOT-RUN ]; then
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" RUN NOT-RUN - - "stopped after $STOPPED failed (--keep-going runs the rest)"
    else
      printf '%-12s %-5s %-8s %-5s %-7s %s\n' "$lane" RUN "$result" "$(getv "$lane" rc)" \
        "$(fmt_time "$(getv "$lane" secs)")" "$(getv "$lane" log)"
    fi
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
