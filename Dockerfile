# DBBASIC Object Server — container image.
#
# This is a second deployment path alongside the bare-VM systemd installer
# (scripts/install.sh, docs/single-vm-deployment.md). See
# docs/docker-deployment.md for the full story, especially what ships baked
# into this image versus what must live on a mounted volume.
FROM python:3.14-slim AS app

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

# The code is NOT pip-installed. The server, the daemon and the tests all run
# from the source tree (`uvicorn object_server:app` puts the working directory
# on sys.path; `python object_daemon.py` puts the script's directory there),
# and the pyproject's py-modules list is not even the full set of modules the
# server imports. An editable install added a finder to every interpreter
# start (about 8 ms each, paid again by every sandbox worker boot) for no
# import that the working directory did not already give. Only the
# dependencies are installed.
#
# Owned by the service user from the start: the server writes into the
# packages directory at runtime, and chown-ing a copied tree afterwards would
# store the whole tree a second time as a layer.
RUN install -d -o dbbasic -g dbbasic /opt/dbbasic-object-server
WORKDIR /opt/dbbasic-object-server

# Install the runtime dependencies in their own layer, before the source is
# copied, so ordinary code changes do not re-download them on every rebuild:
# the `server` extra (uvicorn, websockets) plus the `scheduler` extra
# (croniter). The scheduler extra is here because this one image also runs
# the daemon (docker-compose.yml's object-daemon service), and every
# schedule the shipped packages declare is cron: without croniter the daemon
# can never compute a next run, and no scheduled pass runs. Keep these pins
# in sync with pyproject.toml's [project.optional-dependencies] `server` and
# `scheduler` lists; tests/test_docker_dependencies.py fails when they differ.
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir "uvicorn>=0.30.0" "websockets>=12.0" "croniter>=2.0"

# .dockerignore keeps git history, tests, docs, caches, and any local
# data/objects/ runtime state out of this layer -- see its comments.
COPY --chown=dbbasic:dbbasic . .
# Root runs only these two root-owned copies (and the root-owned interpreter,
# with -I -S): the checkout above is owned by `dbbasic`, and a file the
# server can edit must never be something root executes.
COPY --chown=root:root --chmod=0755 scripts/docker-entrypoint.sh /usr/local/bin/dbbasic-entrypoint
COPY --chown=root:root --chmod=0644 object_sandbox_launcher.py /usr/local/lib/dbbasic/object_sandbox_launcher.py

# The git commit this image was built from, shown by GET /admin/status and the
# startup line (object_server._build_commit). Passed in because the build
# context has no .git (.dockerignore, and a `git archive` tree never has one).
# Declared late so a new value rebuilds only the layers after it. Empty means
# unknown; the server ignores anything that is not 7 to 40 hex characters.
ARG BUILD_COMMIT=""
RUN printf '%s\n' "$BUILD_COMMIT" > BUILD_COMMIT \
    && chown dbbasic:dbbasic BUILD_COMMIT

# Compile the bytecode now, as the service user (so the files are its own),
# so a cold start never compiles and a read-only root filesystem loses
# nothing. Timestamp-checked: an edited source file is still picked up.
# `-l`: the top-level modules only; objects under packages/ are read as
# source by the sandbox, not imported.
USER dbbasic
RUN python -m compileall -q -j 0 -l .
USER root

# Persistent state lives outside the checkout, the same separation
# docs/single-vm-deployment.md keeps between /opt (code) and /var/lib (data).
# These are the paths an operator mounts as volumes; see docker-compose.yml.
# PYTHONUNBUFFERED: the daemon prints its boot banner (croniter, sandbox,
# inert handlers) with plain print(); under Docker stdout is a pipe, so
# without this `docker logs` shows nothing until the buffer fills or the
# process stops.
ENV PYTHONUNBUFFERED=1 \
    DBBASIC_OBJECTS_DIR=/data/objects \
    DBBASIC_DATA_DIR=/data/state \
    DBBASIC_PACKAGES_DIR=/opt/dbbasic-object-server/packages

# Pre-create the mount points and own them as the service user. When Docker
# mounts an empty named volume over one of these paths, it copies this
# layer's ownership into the new volume on first run, so the app never has
# to write into a root-owned directory.
RUN mkdir -p /data/objects /data/state \
    && chown -R dbbasic:dbbasic /data \
    && chmod 0700 /data/objects /data/state

# The container starts as root so the entrypoint can start the sandbox
# launcher; it then runs the server as `dbbasic` (setpriv). For a one-off
# command use `docker compose exec -u dbbasic ...`, so files it writes on
# the volumes stay the server's.
USER root

EXPOSE 8001

# Exec form, standard library only (no curl in the image): a connection error
# or a status of 400 or more fails the check, like `curl -f`.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import http.client,sys; c = http.client.HTTPConnection('127.0.0.1', 8001, timeout=4); c.request('GET', '/health'); sys.exit(c.getresponse().status >= 400)"]

ENTRYPOINT ["/usr/local/bin/dbbasic-entrypoint"]
# Bind 0.0.0.0, unlike the bare-VM unit's 127.0.0.1 -- there, Caddy runs on
# the same host and reaches uvicorn over loopback; here, the container's own
# network namespace means Docker's port mapping / Coolify's proxy need
# 0.0.0.0 to reach this process at all.
CMD ["uvicorn", "object_server:app", "--host", "0.0.0.0", "--port", "8001"]

# Optional "tools" image: the same server plus the few third-party libraries
# that ported tool objects import (image work, YAML, HTTP, Markdown). The server itself
# stays stdlib-only; build this only if you run such objects:
#   docker build --target tools -t dbbasic-object-server:tools .
# Heavy OCR/ML stacks (tesseract, paddle, easyocr, opencv) are deliberately not
# here: run them as their own service. Pins are exact so rebuilds match.
FROM app AS tools
USER root
RUN python -m pip install --no-cache-dir \
        "pillow==12.0.0" "pyyaml==6.0.3" "requests==2.32.5" "markdown==3.10.2"

# The default image (`docker build .`, docker-compose.yml) is the stdlib-only
# server above: Docker builds the LAST stage unless told otherwise.
FROM app
