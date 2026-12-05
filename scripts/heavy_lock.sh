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
# ends (failure, INT, TERM). The command sees HEAVY_LOCK_HELD=1, which makes
# scripts/gate.sh skip taking the lock again. The exit status is the command's.
#
# Environment: HEAVY_LOCK_REPORT (seconds between "waiting" lines, default 30),
# HEAVY_LOCK_POLL (seconds between tries, default 1).
set -u
[ $# -ge 1 ] || { echo "usage: scripts/heavy_lock.sh <command...>" >&2; exit 2; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
COMMON="$(git -C "$REPO" rev-parse --git-common-dir)" || { echo "heavy_lock: not a git checkout" >&2; exit 2; }
case "$COMMON" in /*) ;; *) COMMON="$REPO/$COMMON";; esac
LOCK="$COMMON/gate-lock"
REPORT="${HEAVY_LOCK_REPORT:-30}"
POLL="${HEAVY_LOCK_POLL:-1}"

if [ -n "${HEAVY_LOCK_HELD:-}" ]; then exec "$@"; fi   # already inside the lock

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
trap 'on_signal -INT 130' INT
trap 'on_signal -TERM 143' TERM
trap 'on_signal -HUP 129' HUP

reported=""
while ! take "$@"; do
  pid="$(holder)"
  if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
    # re-read just before removing: only take over if it is still the dead one
    if [ "$(holder)" = "$pid" ]; then
      echo "heavy_lock: taking over a stale lock ($(describe); that pid is gone)" >&2
      stale="$LOCK.stale.$$"
      mv "$LOCK" "$stale" 2>/dev/null && rm -rf "$stale"
      continue
    fi
  fi
  if [ -z "$reported" ] || [ $((SECONDS - reported)) -ge "$REPORT" ]; then
    echo "heavy_lock: waiting for the heavy-job lock, held by $(describe)" >&2
    reported=$SECONDS
  fi
  sleep "$POLL"
done

HEAVY_LOCK_HELD=1; export HEAVY_LOCK_HELD
"$@" &
CHILD=$!
wait "$CHILD"
rc=$?
CHILD=""
exit "$rc"
