# DBBASIC Object Server — container image.
#
# This is a second deployment path alongside the bare-VM systemd installer
# (scripts/install.sh, docs/single-vm-deployment.md). See
# docs/docker-deployment.md for the full story, especially what ships baked
# into this image versus what must live on a mounted volume.
FROM python:3.14-slim AS app

# curl is added deliberately, only so the HEALTHCHECK below can make a plain
# HTTP call to /health without pulling in a Python HTTP client at build time.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Non-root service user, mirroring the `dbbasic` service user that
# scripts/install.sh creates for the bare-VM systemd unit -- the process
# does not run as root in the container either.
RUN useradd --system --create-home --home-dir /home/dbbasic --shell /usr/sbin/nologin dbbasic \
    && useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin dbbasic-sandbox

# User objects (u_<uid>_*) run as `dbbasic-sandbox`, a second user that owns
# nothing, started by object_sandbox_launcher.py -- the one process that runs
# as root, and only to switch to that user (docs/runtime-contract.md "User
# Object Isolation"). The entrypoint starts it, then drops to `dbbasic` for
# the server. No capabilities beyond Docker's defaults are needed.

WORKDIR /opt/dbbasic-object-server

# Install the runtime dependencies (the `server` extra) in their own layer,
# before the source is copied, so ordinary code changes do not re-download
# them on every rebuild. Keep these pins in sync with pyproject.toml's
# [project.optional-dependencies] server list.
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir "uvicorn>=0.30.0" "websockets>=12.0"

COPY . .
# .dockerignore keeps git history, tests, docs, caches, and any local
# data/objects/ runtime state out of this layer -- see its comments.
RUN python -m pip install --no-cache-dir -e ".[server]" \
    && chmod +x scripts/docker-entrypoint.sh \
    && install -D -o root -g root -m 0755 scripts/docker-entrypoint.sh /usr/local/bin/dbbasic-entrypoint \
    && install -D -o root -g root -m 0644 object_sandbox_launcher.py \
        /usr/local/lib/dbbasic/object_sandbox_launcher.py
# Root runs only those two root-owned copies (and the root-owned interpreter,
# with -I -S): the checkout below is owned by `dbbasic`, and a file the
# server can edit must never be something root executes.

# Persistent state lives outside the checkout, the same separation
# docs/single-vm-deployment.md keeps between /opt (code) and /var/lib (data).
# These are the paths an operator mounts as volumes; see docker-compose.yml.
ENV DBBASIC_OBJECTS_DIR=/data/objects \
    DBBASIC_DATA_DIR=/data/state \
    DBBASIC_PACKAGES_DIR=/opt/dbbasic-object-server/packages

# Pre-create the mount points and own them as the service user. When Docker
# mounts an empty named volume over one of these paths, it copies this
# layer's ownership into the new volume on first run, so the app never has
# to write into a root-owned directory.
RUN mkdir -p /data/objects /data/state \
    && chown -R dbbasic:dbbasic /data /opt/dbbasic-object-server \
    && chmod 0700 /data/objects /data/state

# The container starts as root so the entrypoint can start the sandbox
# launcher; it then runs the server as `dbbasic` (setpriv). For a one-off
# command use `docker compose exec -u dbbasic ...`, so files it writes on
# the volumes stay the server's.
USER root

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8001/health || exit 1

ENTRYPOINT ["/usr/local/bin/dbbasic-entrypoint"]
# Bind 0.0.0.0, unlike the bare-VM unit's 127.0.0.1 -- there, Caddy runs on
# the same host and reaches uvicorn over loopback; here, the container's own
# network namespace means Docker's port mapping / Coolify's proxy need
# 0.0.0.0 to reach this process at all.
CMD ["uvicorn", "object_server:app", "--host", "0.0.0.0", "--port", "8001"]

# Optional "tools" image: the same server plus the few third-party libraries
# that ported tool objects import (image work, YAML, HTTP). The server itself
# stays stdlib-only; build this only if you run such objects:
#   docker build --target tools -t dbbasic-object-server:tools .
# Heavy OCR/ML stacks (tesseract, paddle, easyocr, opencv) are deliberately not
# here: run them as their own service. Pins are exact so rebuilds match.
FROM app AS tools
USER root
RUN python -m pip install --no-cache-dir \
        "pillow==12.0.0" "pyyaml==6.0.3" "requests==2.32.5"

# The default image (`docker build .`, docker-compose.yml) is the stdlib-only
# server above: Docker builds the LAST stage unless told otherwise.
FROM app
