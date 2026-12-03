"""Signal a user-code worker from a test, whoever it runs as.

Where there is no root launcher (macOS, CI) the worker is this process's own
user and ``os.kill`` is enough. Under the real setup the worker is the
sandbox user's and ``os.kill`` is refused; the Linux lane
(scripts/test_linux_sandbox.sh) then offers a root helper on the socket
named by DBBASIC_TEST_SIGNAL_SOCKET (tests/linux_sandbox/signal_helper.py).
Without it the test skips, as it did before the lane existed.
"""
from __future__ import annotations

import json
import os
import signal
import socket

import pytest

SOCKET_ENV = "DBBASIC_TEST_SIGNAL_SOCKET"


def signal_worker(pid: int, sig: int = signal.SIGKILL) -> None:
    try:
        os.kill(pid, sig)
        return
    except PermissionError:
        pass
    path = os.environ.get(SOCKET_ENV)
    if not path:
        pytest.skip("the worker runs as the sandbox user and this process cannot signal it; "
                    "scripts/test_linux_sandbox.sh runs this test with a root helper")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(path)
        conn.sendall(json.dumps({"pid": pid, "signal": signal.Signals(sig).name}).encode())
        reply = conn.recv(256).decode()
    assert reply == "ok", f"the signal helper answered {reply!r} for pid {pid}"
