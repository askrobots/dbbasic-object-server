#!/bin/sh
#
# Entrypoint of the Linux sandbox test image (scripts/test_linux_sandbox.sh).
#
# As root it starts the test-only signal helper, then hands over to the
# image's real entrypoint, unchanged: that starts the sandbox launcher as
# root and drops to `dbbasic` for the command (the tests).
set -eu

if [ "$(id -u)" = "0" ]; then
  SOCKET=/run/dbbasic-test/signal.sock
  PYTHON="$(command -v python)"
  "${PYTHON}" -I -S /usr/local/lib/dbbasic-test/signal_helper.py \
    --socket "${SOCKET}" --client-user dbbasic --target-user dbbasic-sandbox &
  tries=0
  while [ ! -S "${SOCKET}" ] && [ "${tries}" -lt 50 ]; do
    sleep 0.1
    tries=$((tries + 1))
  done
  if [ ! -S "${SOCKET}" ]; then
    echo "[dbbasic-test] the signal helper did not start" >&2
    exit 1
  fi
  export DBBASIC_TEST_SIGNAL_SOCKET="${SOCKET}"
fi

exec /usr/local/bin/dbbasic-entrypoint "$@"
