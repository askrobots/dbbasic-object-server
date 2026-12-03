"""The Linux lane's root signal helper (tests/linux_sandbox/signal_helper.py)
refuses everything but SIGKILL or SIGSTOP to a process of the sandbox user.

It runs as root in the test image, so what it refuses is pinned here. That it
does signal a sandbox-user process is shown by the tests that use it
(tests/sandbox_signals.py) when scripts/test_linux_sandbox.sh runs them.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "linux_sandbox"))

import signal_helper  # noqa: E402

NOBODY_ELSE = 2 ** 31 - 2  # a uid no process here has


@pytest.mark.parametrize("body, why", [
    (b"not json", "not JSON"),
    (b"[1, 9]", "exactly pid and signal"),
    (b'{"pid": 5}', "exactly pid and signal"),
    (b'{"pid": 5, "signal": "SIGKILL", "group": true}', "exactly pid and signal"),
    (b'{"pid": "5", "signal": "SIGKILL"}', "integer above 1"),
    (b'{"pid": true, "signal": "SIGKILL"}', "integer above 1"),
    (b'{"pid": 1, "signal": "SIGKILL"}', "integer above 1"),
    (b'{"pid": -1, "signal": "SIGKILL"}', "integer above 1"),
    (b'{"pid": 0, "signal": "SIGKILL"}', "integer above 1"),
    (b'{"pid": 5, "signal": "SIGTERM"}', "SIGKILL or SIGSTOP"),
    (b'{"pid": 5, "signal": 9}', "SIGKILL or SIGSTOP"),
])
def test_a_malformed_request_is_refused(body, why):
    reply = signal_helper.handle(body, NOBODY_ELSE)
    assert reply.startswith("refused: ") and why in reply


@pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open"),
                    reason="needs Linux /proc and pidfd_open")
def test_a_process_that_is_not_the_sandbox_users_is_left_alone():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        ask = json.dumps({"pid": proc.pid, "signal": "SIGKILL"}).encode()
        assert signal_helper.handle(ask, NOBODY_ELSE) == "refused: the process is not the sandbox user's"
        assert proc.poll() is None
        # Sanity: the same request is honoured when the uid is the target's.
        assert signal_helper.handle(ask, os.getuid()) == "ok"
        assert proc.wait(5) == -9
        gone = signal_helper.handle(ask, os.getuid())
        assert gone.startswith("refused: no such process")
    finally:
        proc.kill()
        proc.wait()
