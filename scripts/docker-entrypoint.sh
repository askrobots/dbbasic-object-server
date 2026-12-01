#!/bin/sh
#
# DBBASIC Object Server — container entrypoint.
#
# Mirrors scripts/install.sh's first-boot admin-token behavior for the
# container path: if DBBASIC_ADMIN_TOKEN is not set in the environment,
# generate one once, persist it under the mounted data directory so it
# survives restarts and image rebuilds, and print it clearly to stdout on
# that first boot only. An existing persisted token is never overwritten,
# and no token is ever baked into the image — only into the runtime-only
# data volume.
#
# On later boots, if DBBASIC_ADMIN_TOKEN still is not set explicitly, the
# persisted token file is read instead of generating a new one.
#
# Started as root (the image's default), it first does the one thing that
# needs root: start the sandbox launcher (object_sandbox_launcher.py), which
# runs user objects as the separate `dbbasic-sandbox` user. Then it re-runs
# itself as `dbbasic` (setpriv: real/effective/saved ids, no supplementary
# groups) and everything below, the server included, runs unprivileged.
# Docker's default capabilities (SETUID, SETGID, CHOWN, KILL) are enough.
# Started as any other user (`--user`, Kubernetes runAsNonRoot) it skips the
# launcher, and user objects are refused with a reason in
# `object_sandbox.py --status`; admin, system and package objects run.
#
# One launcher per container: the object-daemon service runs this same
# entrypoint and so gets its own.
set -eu

if [ "$(id -u)" = "0" ]; then
  SOCKET="${DBBASIC_SANDBOX_LAUNCHER_SOCKET:-/run/dbbasic-sandbox/launcher.sock}"
  if [ "${DBBASIC_SANDBOX_LAUNCHER:-on}" != "off" ]; then
    # -I -S: root's interpreter ignores the environment, the current
    # directory and site-packages (the editable install points into a
    # checkout the server user owns). The launcher is stdlib only. The loop
    # restarts it if it ever exits; until it is back, user objects are
    # refused (its workers die with it), never run without it.
    PYTHON="$(command -v python)"
    (
      while :; do
        "${PYTHON}" -I -S /usr/local/lib/dbbasic/object_sandbox_launcher.py \
          --socket "${SOCKET}" --server-user dbbasic --sandbox-user dbbasic-sandbox \
          --python "${PYTHON}" --worker /opt/dbbasic-object-server/object_sandbox.py || true
        echo "[dbbasic] the sandbox launcher exited; restarting it in 5 seconds" >&2
        sleep 5
      done
    ) &
    tries=0
    while [ ! -S "${SOCKET}" ] && [ "${tries}" -lt 50 ]; do
      sleep 0.1
      tries=$((tries + 1))
    done
    if [ ! -S "${SOCKET}" ]; then
      echo "[dbbasic] the sandbox launcher did not start; user objects will be refused" >&2
    fi
  fi
  exec setpriv --reuid=dbbasic --regid=dbbasic --clear-groups -- "$0" "$@"
fi

DATA_DIR="${DBBASIC_DATA_DIR:-/data/state}"
TOKEN_FILE="${DATA_DIR}/admin_token"

mkdir -p "${DATA_DIR}"
# The sandbox user must not traverse, stat or chmod anything in here.
# Volumes created before this rule may be 0755; the server re-checks too.
for dir in "${DATA_DIR}" "${DBBASIC_OBJECTS_DIR:-}"; do
  if [ -n "${dir}" ] && [ -d "${dir}" ] && [ -O "${dir}" ]; then
    chmod 0700 "${dir}"
  fi
done

if [ -z "${DBBASIC_ADMIN_TOKEN:-}" ]; then
  if [ -f "${TOKEN_FILE}" ]; then
    DBBASIC_ADMIN_TOKEN="$(cat "${TOKEN_FILE}")"
  else
    DBBASIC_ADMIN_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
    umask 077
    printf '%s' "${DBBASIC_ADMIN_TOKEN}" >"${TOKEN_FILE}"
    printf '\n'
    printf '============================================================\n'
    printf ' DBBASIC: generated a new admin token on first boot.\n'
    printf ' Save it now -- it is only printed here, once:\n'
    printf '\n   %s\n\n' "${DBBASIC_ADMIN_TOKEN}"
    printf ' Persisted at (inside the container): %s\n' "${TOKEN_FILE}"
    printf ' To pin it explicitly (recommended once you have a real\n'
    printf ' deployment, e.g. Coolify-managed environment variables),\n'
    printf ' set DBBASIC_ADMIN_TOKEN yourself and it will be used instead.\n'
    printf '============================================================\n\n'
  fi
fi

export DBBASIC_ADMIN_TOKEN

exec "$@"
