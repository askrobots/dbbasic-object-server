# Test layer for scripts/test_linux_sandbox.sh: the real image plus what the
# tests need and the image must never ship. Built on top of the image of the
# commit under test (BASE), never pushed, never deployed.
#
#   - git: five tests read an earlier release with `git archive` or build a
#     scratch repository. The version is held to one upstream release; the
#     Debian revision floats, because Debian removes superseded revisions.
#   - pytest and everything it pulls in, at exact versions.
#   - a root helper that signals a sandbox-user process for a test
#     (signal_helper.py), and an entrypoint that starts it and then runs the
#     image's real entrypoint unchanged.
ARG BASE
FROM ${BASE}

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends "git=1:2.47.*" \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

RUN python -m pip install --no-cache-dir \
        "pytest==9.2.0" "pluggy==1.7.0" "iniconfig==2.3.1" "packaging==26.4" "pygments==2.21.0"

# Root-owned, like the launcher's copy: root never runs a file the server
# user can edit.
COPY --chown=root:root --chmod=0644 signal_helper.py /usr/local/lib/dbbasic-test/signal_helper.py
COPY --chown=root:root --chmod=0755 entrypoint.sh /usr/local/bin/dbbasic-test-entrypoint

ENTRYPOINT ["/usr/local/bin/dbbasic-test-entrypoint"]
