#!/usr/bin/env bash
#
# DBBASIC Object Server — single-VM installer for Debian/Ubuntu.
#
# What it does (idempotent — safe to re-run):
#   - installs python3, venv, pip, git
#   - creates the `dbbasic` service user and the standard directory layout
#   - creates the `dbbasic-sandbox` user that user objects run as, and a small
#     root launcher unit that starts them (dbbasic-sandbox-launcher.service)
#   - clones (or reuses) the server under /opt/dbbasic-object-server
#   - builds a virtualenv and installs the server
#   - writes /etc/dbbasic-object-server.env with a freshly generated admin
#     token (only if the file does not already exist — never overwrites yours)
#   - installs and starts a systemd unit bound to 127.0.0.1:8001
#   - runs the filesystem checker and a health check
#
# What it deliberately does NOT do (these are short, deliberate follow-ups
# printed at the end, and covered in docs/quickstart.md):
#   - create your admin user / turn on password login
#   - enable source writes, file writes, or package installs
#   - configure a public domain / TLS proxy
#
# Read it before you run it. Then:  sudo bash scripts/install.sh
#
#   --version 2026.11v1   install that release (a tag) instead of the newest main, and say so in
#                         /health (data/installed.json). Running again with another release moves to it.
#
# For a box on the public internet with nobody signed up yet, scripts/one-click-install.sh runs this
# and then closes it up (login, permissions, a setup code, HTTPS).
#
set -euo pipefail

VERSION=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:?--version needs a release, such as 2026.11v1}"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

REPO_URL="${DBBASIC_REPO_URL:-https://github.com/askrobots/dbbasic-object-server.git}"
CODE_DIR="${DBBASIC_CODE_DIR:-/opt/dbbasic-object-server}"
STATE_DIR="${DBBASIC_STATE_DIR:-/var/lib/dbbasic-object-server}"
ENV_FILE="${DBBASIC_ENV_FILE:-/etc/dbbasic-object-server.env}"
UNIT_FILE="/etc/systemd/system/dbbasic-object-server.service"
DAEMON_UNIT_FILE="/etc/systemd/system/dbbasic-object-daemon.service"
LAUNCHER_UNIT_FILE="/etc/systemd/system/dbbasic-sandbox-launcher.service"
LAUNCHER_COPY="/usr/local/lib/dbbasic/object_sandbox_launcher.py"
LAUNCHER_SOCKET="/run/dbbasic-sandbox/launcher.sock"
SERVICE_USER="dbbasic"
SANDBOX_USER="dbbasic-sandbox"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m warn:\033[0m %s\n' "$*"; }

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root:  sudo bash scripts/install.sh" >&2
  exit 1
fi

say "Installing system packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git

say "Creating service user and directory layout"
if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home "${STATE_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi
# User objects run as this second user: it owns nothing and is in no group,
# so it cannot chmod, utime or even stat the server's files.
if ! id "${SANDBOX_USER}" >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "${SANDBOX_USER}"
fi
mkdir -p "${CODE_DIR}" "${STATE_DIR}/objects" "${STATE_DIR}/data"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${CODE_DIR}" "${STATE_DIR}"
chmod 755 "${CODE_DIR}"
chmod 750 "${STATE_DIR}"
# 0700 (0750 before the sandbox user existed): re-running the installer
# closes an existing install's directories too.
chmod 700 "${STATE_DIR}/objects" "${STATE_DIR}/data"

say "Fetching server code into ${CODE_DIR}"
if [[ -d "${CODE_DIR}/.git" ]]; then
  if [[ -n "${VERSION}" ]]; then
    sudo -u "${SERVICE_USER}" git -C "${CODE_DIR}" fetch -q --tags origin
  else
    sudo -u "${SERVICE_USER}" git -C "${CODE_DIR}" pull --ff-only
  fi
else
  sudo -u "${SERVICE_USER}" git clone "${REPO_URL}" "${CODE_DIR}"
fi
if [[ -n "${VERSION}" ]]; then
  # a release is a tag: a branch of the same name must not stand in for it
  if ! sudo -u "${SERVICE_USER}" git -C "${CODE_DIR}" rev-parse -q --verify "refs/tags/${VERSION}^{commit}" >/dev/null; then
    echo "No release named ${VERSION} in ${REPO_URL}" >&2
    exit 1
  fi
  sudo -u "${SERVICE_USER}" git -C "${CODE_DIR}" -c advice.detachedHead=false checkout -q --detach "refs/tags/${VERSION}"
fi

say "Building virtualenv and installing the server"
# `scheduler` (croniter) is for the daemon unit installed below: every schedule the shipped packages
# declare is cron, and without croniter the daemon can never compute a next run.
if [[ ! -x "${CODE_DIR}/.venv/bin/python" ]]; then
  sudo -u "${SERVICE_USER}" python3 -m venv "${CODE_DIR}/.venv"
fi
sudo -u "${SERVICE_USER}" "${CODE_DIR}/.venv/bin/python" -m pip install -q --upgrade pip
sudo -u "${SERVICE_USER}" "${CODE_DIR}/.venv/bin/python" -m pip install -q -e "${CODE_DIR}[server,scheduler]"

say "Recording what was installed (${STATE_DIR}/data/installed.json, shown by /health)"
COMMIT="$(sudo -u "${SERVICE_USER}" git -C "${CODE_DIR}" rev-parse HEAD)"
printf '{"release": "%s", "commit": "%s", "installed_at": "%s"}\n' \
  "${VERSION}" "${COMMIT}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "${STATE_DIR}/data/installed.json"
chown "${SERVICE_USER}:${SERVICE_USER}" "${STATE_DIR}/data/installed.json"

if [[ -f "${ENV_FILE}" ]]; then
  warn "${ENV_FILE} already exists — keeping it (admin token unchanged)"
else
  say "Writing ${ENV_FILE} with a freshly generated admin token"
  ADMIN_TOKEN="$("${CODE_DIR}/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat > "${ENV_FILE}" <<EOF
# Generated by scripts/install.sh. Edit deliberately; restart the service after changes.
DBBASIC_OBJECTS_DIR=${STATE_DIR}/objects
DBBASIC_DATA_DIR=${STATE_DIR}/data
DBBASIC_BACKUPS_DIR=${STATE_DIR}/data/backups
DBBASIC_PACKAGES_DIR=${CODE_DIR}/packages
DBBASIC_ADMIN_TOKEN=${ADMIN_TOKEN}

# First-boot posture: writes and public code execution stay closed until you
# have login, backups, and proxy access confirmed. Turn these on deliberately
# (see docs/quickstart.md and docs/single-vm-deployment.md).
DBBASIC_ENABLE_SOURCE_WRITES=false
DBBASIC_ENABLE_FILE_WRITES=false
DBBASIC_ENABLE_PACKAGE_INSTALLS=false
DBBASIC_ENABLE_PACKAGE_RESTORE=false
DBBASIC_ENABLE_PASSWORD_LOGIN=false
DBBASIC_COOKIE_SECURE=true

# Clean page URLs (/notes, /tasks) resolved to objects and seeded view
# records. Without this every app page 404s before routes are even
# consulted -- the flag exists for API-only deployments, but the app
# suite is the product, so it ships ON (found via the e2e browser lane,
# whose fixture was the only place all the required flags appeared
# together).
DBBASIC_ENABLE_SITE_ROUTES=true

# Permissions start in the open; move to audit, then enforcement, once a
# policy and login are in place (docs/permissions-model.md).
DBBASIC_ENABLE_PERMISSION_AUDIT=false
DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=false

# Conservative traffic and safety limits.
DBBASIC_MAX_REQUEST_BYTES=1048576
DBBASIC_MAX_CONCURRENT_REQUESTS=64
DBBASIC_MAX_CONCURRENT_EXECUTIONS=8
DBBASIC_OBJECT_TIMEOUT_SECONDS=5
DBBASIC_RATE_LIMIT_REQUESTS=1000
DBBASIC_RATE_LIMIT_WINDOW_SECONDS=60
DBBASIC_RATE_LIMIT_TRUST_PROXY_HEADERS=true
DBBASIC_LOGIN_LOCKOUT_ATTEMPTS=5
DBBASIC_LOGIN_LOCKOUT_WINDOW_SECONDS=900
DBBASIC_ENABLE_REALTIME=true
EOF
fi
chown root:"${SERVICE_USER}" "${ENV_FILE}"
chmod 640 "${ENV_FILE}"

say "Installing the sandbox launcher (${LAUNCHER_COPY}, root-owned)"
# Root runs a root-owned copy with the system interpreter (-I -S: no
# environment, no site-packages), never the file in the checkout, which the
# service user can edit. The worker it starts may come from the checkout:
# it runs as ${SANDBOX_USER}, which has less than ${SERVICE_USER} already has.
install -D -o root -g root -m 0644 "${CODE_DIR}/object_sandbox_launcher.py" "${LAUNCHER_COPY}"
cat > "${LAUNCHER_UNIT_FILE}" <<EOF
[Unit]
Description=DBBASIC sandbox launcher (starts user-object workers as ${SANDBOX_USER})
Before=dbbasic-object-server.service dbbasic-object-daemon.service

[Service]
User=root
ExecStart=/usr/bin/python3 -I -S ${LAUNCHER_COPY} --socket ${LAUNCHER_SOCKET} --server-user ${SERVICE_USER} --sandbox-user ${SANDBOX_USER} --python ${CODE_DIR}/.venv/bin/python --worker ${CODE_DIR}/object_sandbox.py
RuntimeDirectory=dbbasic-sandbox
RuntimeDirectoryMode=0750
Restart=on-failure
RestartSec=2
# Workers inherit everything below. What the launcher itself needs: switch
# uid/gid, kill its workers, give its socket directory to the server's
# group, and create a network namespace per worker.
CapabilityBoundingSet=CAP_SETUID CAP_SETGID CAP_KILL CAP_CHOWN CAP_SYS_ADMIN
NoNewPrivileges=true
UMask=0077
ProtectSystem=strict
ProtectHome=true
ProtectProc=invisible
PrivateTmp=true
PrivateDevices=true
PrivateNetwork=true
IPAddressDeny=any
RestrictAddressFamilies=AF_UNIX
RestrictNamespaces=net
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
RestrictRealtime=true
RestrictSUIDSGID=true
LockPersonality=true
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
EOF

say "Installing systemd unit"
cat > "${UNIT_FILE}" <<EOF
[Unit]
Description=DBBASIC Object Server
After=network-online.target dbbasic-sandbox-launcher.service
Wants=network-online.target dbbasic-sandbox-launcher.service

[Service]
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${CODE_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${CODE_DIR}/.venv/bin/uvicorn object_server:app --host 127.0.0.1 --port 8001 --no-access-log
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=${STATE_DIR}

[Install]
WantedBy=multi-user.target
EOF

# The background daemon (object_daemon.py): scheduled tasks -- package
# schedules and the methods objects schedule for themselves with
# _schedule -- the queue, change dispatch, retention and cleanup passes.
# Without it a box looks healthy while nothing time-driven ever happens.
# Same user, code, env file and data dir as the server; no port.
cat > "${DAEMON_UNIT_FILE}" <<EOF
[Unit]
Description=DBBASIC Object Server daemon (scheduler, queue, background passes)
After=network-online.target dbbasic-object-server.service dbbasic-sandbox-launcher.service
Wants=network-online.target dbbasic-sandbox-launcher.service

[Service]
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${CODE_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${CODE_DIR}/.venv/bin/python object_daemon.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=${STATE_DIR}

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable -q dbbasic-sandbox-launcher dbbasic-object-server dbbasic-object-daemon
# restart, not start: a second run has new code (another release, or a newer main) to load
systemctl restart dbbasic-sandbox-launcher
systemctl restart dbbasic-object-server dbbasic-object-daemon

say "Running filesystem checks"
set -a; . "${ENV_FILE}"; set +a
( cd "${CODE_DIR}" && .venv/bin/python -m deployment_checks ) || warn "deployment_checks reported issues (see above)"

say "User-object isolation (object_sandbox.py --status)"
( cd "${CODE_DIR}" && sudo -u "${SERVICE_USER}" .venv/bin/python object_sandbox.py --status ) \
  || warn "user objects (u_<id>_*) will be refused on this host; the status above says why"

say "Health check"
sleep 2
if curl -fsS http://127.0.0.1:8001/health >/dev/null; then
  say "Server is up on 127.0.0.1:8001"
else
  warn "Health check failed — see: journalctl -u dbbasic-object-server -e"
fi

cat <<EOF

$(printf '\033[1;32mInstalled.\033[0m') Next, deliberate steps (docs/quickstart.md):

  1. Create your admin user and turn on login:
       cd ${CODE_DIR}
       sudo -u ${SERVICE_USER} DBBASIC_DATA_DIR=${STATE_DIR}/data \\
         .venv/bin/python object_identity_cli.py create-superuser --user-id you --email you@example.com
       # then set DBBASIC_ENABLE_PASSWORD_LOGIN=true in ${ENV_FILE} and:
       sudo systemctl restart dbbasic-object-server

  2. Put a domain and TLS in front (Caddy), then enable package installs to
     add apps. Your admin token is in ${ENV_FILE} (DBBASIC_ADMIN_TOKEN).

  Watch logs:   journalctl -u dbbasic-object-server -f
  Daemon logs:  journalctl -u dbbasic-object-daemon -f
EOF
