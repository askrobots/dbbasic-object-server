#!/usr/bin/env bash
# Run a command while holding the heavy-job lock, so two heavy jobs (the gate,
# an agent's whole test suite) never run at once on one machine.
#
#   scripts/heavy_lock.sh <command...>
#
# The lock is a directory, <git common dir>/gate-lock/, shared by every
# worktree of the repository. Inside it: `pid` (the holder's pid) and `command`.
# If the lock is held, this waits its turn, saying who holds it every 30 s
# (HEAVY_LOCK_REPORT seconds). A lock whose pid is gone is stale: it is taken
# over, with a message. The lock is released when the command ends, however it
# ends (failure, INT, TERM). The command sees HEAVY_LOCK_HELD=<this lock's path>, which makes
# scripts/gate.sh skip taking the lock again. The exit status is the command's.
#
# Environment: HEAVY_LOCK_REPORT (seconds between "waiting" lines, default 30),
# HEAVY_LOCK_POLL (seconds between tries, default 1), HEAVY_LOCK_STALE_EMPTY
# (a lock directory with no pid file counts as stale after this many seconds, default 10).
set -u
[ $# -ge 1 ] || { echo "usage: scripts/heavy_lock.sh <command...>" >&2; exit 2; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
COMMON="$(git -C "$REPO" rev-parse --git-common-dir)" || { echo "heavy_lock: not a git checkout" >&2; exit 2; }
case "$COMMON" in /*) ;; *) COMMON="$REPO/$COMMON";; esac
LOCK="$(cd "$COMMON" && pwd)/gate-lock"
REPORT="${HEAVY_LOCK_REPORT:-30}"
POLL="${HEAVY_LOCK_POLL:-1}"
EMPTY_AGE="${HEAVY_LOCK_STALE_EMPTY:-10}"

# Already inside THIS lock (HEAVY_LOCK_HELD names the lock held, so holding
# another checkout's lock, e.g. a gate running tests that make their own
# repos, does not skip this one).
if [ "${HEAVY_LOCK_HELD:-}" = "$LOCK" ]; then exec "$@"; fi

holder() { cat "$LOCK/pid" 2>/dev/null; }
describe() { echo "pid $(holder), running: $(cat "$LOCK/command" 2>/dev/null)"; }

take() {   # mkdir is atomic: exactly one process creates the lock
  mkdir "$LOCK" 2>/dev/null || return 1
  echo "$*" > "$LOCK/command"
  echo $$ > "$LOCK/pid"
}

release() {
  if [ "$(holder)" = "$$" ]; then rm -rf "$LOCK"; fi
}
CHILD=""
on_signal() {
  [ -n "$CHILD" ] && kill "$1" "$CHILD" 2>/dev/null
  [ -n "$CHILD" ] && wait "$CHILD" 2>/dev/null
  release
  exit "$2"
}
trap release EXIT
# INT is passed on as TERM: the command runs in the background (`"$@" &`), and
# a non-interactive bash starts background commands with INT ignored, so an INT
# never reached it; Ctrl-C waited for the whole command to finish.
trap 'on_signal -TERM 130' INT
trap 'on_signal -TERM 143' TERM
trap 'on_signal -HUP 129' HUP

mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null; }   # GNU form first: GNU "stat -f" prints filesystem details to stdout before failing, which garbles the age

# Is the lock stale? A pid that is gone, or no pid file at all in a directory
# older than HEAVY_LOCK_STALE_EMPTY seconds (a holder that died before writing it).
stale_pid() {   # prints the pid read (empty for the pidless case) and returns 0 if stale
  local pid m now
  pid="$(holder)"
  if [ -n "$pid" ]; then
    kill -0 "$pid" 2>/dev/null && return 1
    printf '%s' "$pid"; return 0
  fi
  [ -d "$LOCK" ] || return 1
  m="$(mtime "$LOCK")"; now="$(date +%s)"
  [ -n "$m" ] && [ $((now - m)) -gt "$EMPTY_AGE" ] || return 1
  return 0
}

reported=""
while ! take "$@"; do
  if seen="$(stale_pid)"; then
    # Take over by renaming to a unique name, then check that what we moved is
    # what we judged stale (same pid, still no live holder); otherwise put it back.
    stale="$LOCK.stale.$$"
    if mv "$LOCK" "$stale" 2>/dev/null; then
      now_pid="$(cat "$stale/pid" 2>/dev/null)"
      if [ "$now_pid" = "$seen" ] && { [ -z "$now_pid" ] || ! kill -0 "$now_pid" 2>/dev/null; }; then
        echo "heavy_lock: taking over a stale lock (pid ${now_pid:-none}, running: $(cat "$stale/command" 2>/dev/null); ${now_pid:+that pid is gone}${now_pid:-no pid file, older than ${EMPTY_AGE}s})" >&2
        rm -rf "$stale"
      else
        [ -e "$LOCK" ] || mv "$stale" "$LOCK" 2>/dev/null || true
        [ -e "$stale" ] && rm -rf "$stale"
      fi
      continue
    fi
  fi
  if [ -z "$reported" ] || [ $((SECONDS - reported)) -ge "$REPORT" ]; then
    echo "heavy_lock: waiting for the heavy-job lock, held by $(describe)" >&2
    reported=$SECONDS
  fi
  sleep "$POLL"
done

HEAVY_LOCK_HELD="$LOCK"; export HEAVY_LOCK_HELD
"$@" &
CHILD=$!
wait "$CHILD"
rc=$?
CHILD=""
exit "$rc"
