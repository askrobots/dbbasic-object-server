#!/usr/bin/env bash
# Did this exact commit pass the gate?
#
#   scripts/gate_passed.sh <sha>     exit 0 only if scripts/gate.sh ended with
#                                    GATE: PASS for that commit
#
# gate.sh writes a marker named by the full sha in <git common dir>/gate-pass/
# when it passes; worktrees share the common dir, so this answers from any of
# them. A short sha or a ref is resolved to the full sha first. A commit that
# was never gated, or failed, or does not exist, exits 1.
set -u
[ $# -eq 1 ] || { echo "usage: scripts/gate_passed.sh <sha>" >&2; exit 2; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SHA="$(git -C "$REPO" rev-parse --verify --quiet "$1^{commit}")" || { echo "gate_passed: not a commit: $1" >&2; exit 1; }
DIR="$(git -C "$REPO" rev-parse --git-common-dir)" || exit 1
case "$DIR" in /*) ;; *) DIR="$REPO/$DIR";; esac
if [ -f "$DIR/gate-pass/$SHA" ]; then
  exit 0
fi
echo "gate_passed: no gate pass recorded for $SHA" >&2
exit 1
